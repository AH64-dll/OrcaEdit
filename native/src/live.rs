//! Bounded GPU FFmpeg (NV12) and MLT frame/PCM readers with zero-allocation plane
//! recycling, lazy audio startup, instant forward frame stepping, and WGSL GPU grading.
use crate::{list, number, shader::GpuPipeline, string};
use rune::native_surface::{ByteFrame, ColorInfo, Format, PlaneRecycler};
use rune::{AudioOutput, AudioOutputSpec, El, NativeSurface, SampleFormat};
use serde_json::Value;
use std::{
    io::Read,
    process::{Child, Command, Stdio},
    sync::{
        Arc, Mutex,
        mpsc::{self, Receiver, TryRecvError},
    },
    thread,
    time::{Duration, Instant},
};

const MAX_POOLED_FRAMES: usize = 12;
const MAX_INSTANT_STEP_FRAMES: u64 = 4;
// Bound the application's queue to 250 ms at 48 kHz. A Bluetooth sink
// can itself hold more than that. Counting samples already accepted by
// the device against this budget starves the decoder and slows playback.
const MAX_QUEUED_AUDIO_FRAMES: u64 = 12_000;

/// Zero-allocation `[plane0, plane1]` pool shared between the video reader thread and
/// Rune's `NativeSurface` GPU uploader via `PlaneRecycler`.
struct FramePool {
    p0_len: usize,
    p1_len: usize,
    free: Mutex<Vec<[Vec<u8>; 2]>>,
}

impl FramePool {
    fn new(p0_len: usize, p1_len: usize) -> Arc<Self> {
        Arc::new(Self {
            p0_len,
            p1_len,
            free: Mutex::new(Vec::with_capacity(MAX_POOLED_FRAMES)),
        })
    }

    fn acquire(&self) -> [Vec<u8>; 2] {
        if let Ok(mut guard) = self.free.lock()
            && let Some(mut planes) = guard.pop()
        {
            planes[0].resize(self.p0_len, 0);
            planes[1].resize(self.p1_len, 0);
            return planes;
        }
        [vec![0u8; self.p0_len], vec![0u8; self.p1_len]]
    }

    fn return_planes(&self, planes: [Vec<u8>; 2]) {
        if planes[0].capacity() < self.p0_len || planes[1].capacity() < self.p1_len {
            return;
        }
        if let Ok(mut guard) = self.free.lock()
            && guard.len() < MAX_POOLED_FRAMES
        {
            guard.push(planes);
        }
    }
}

impl PlaneRecycler for FramePool {
    fn recycle(&self, planes: [Vec<u8>; 2]) {
        self.return_planes(planes);
    }
}

fn read_exact_or_eof(pipe: &mut impl Read, buf: &mut [u8]) -> usize {
    let mut filled = 0;
    while filled < buf.len() {
        match pipe.read(&mut buf[filled..]) {
            Ok(0) | Err(_) => break,
            Ok(n) => filled += n,
        }
    }
    filled
}

struct VideoReader {
    child: Child,
    rx: Receiver<[Vec<u8>; 2]>,
    pool: Arc<FramePool>,
    nv12: bool,
    captions_baked: bool,
}

impl VideoReader {
    fn open(p: &Value, start: u64, frames: u64, fps: f64) -> Result<Self, String> {
        let (w, h) = (number(&p["width"]) as usize, number(&p["height"]) as usize);
        let use_ffmpeg = p["ffmpeg_live"].is_object();
        let (mut cmd, nv12, captions_baked) = if use_ffmpeg {
            let live = &p["ffmpeg_live"];
            let bin = string(&live["bin"]);
            let seek_mode = string(&live["seek_mode"]);
            let base_in_sec = number(&live["base_in_sec"]);
            let remaining = frames.saturating_sub(start).max(1);
            let mut c = Command::new(bin);
            for arg in list(&live["args_before"]) {
                c.arg(string(arg));
            }
            if seek_mode == "input" {
                let seek_sec = base_in_sec + (start as f64 / fps);
                if seek_sec > 1e-6 {
                    c.args(["-ss", &format!("{seek_sec:.6}")]);
                }
            }
            let start_str = start.to_string();
            let rem_str = remaining.to_string();
            for arg in list(&live["args_after"]) {
                let raw = string(arg);
                if raw == "__ORCA_REMAINING_FRAMES__" {
                    c.arg(&rem_str);
                } else if raw.contains("__ORCA_START_FRAME__") {
                    c.arg(raw.replace("__ORCA_START_FRAME__", &start_str));
                } else {
                    c.arg(raw);
                }
            }
            let is_nv12 = string(&live["pix_fmt"]) == "nv12";
            let baked = live["captions_baked"] == true;
            (c, is_nv12, baked)
        } else {
            let mut c = melt_command(p, start);
            c.args([
                "f=rawvideo",
                "vcodec=rawvideo",
                "pix_fmt=bgra",
                "audio_off=1",
                "progressive=1",
                "colorspace=709",
                "color_range=tv",
                "sample_aspect_num=1",
                "sample_aspect_den=1",
            ])
            .arg(format!("s={w}x{h}"))
            .arg(format!("display_aspect_num={w}"))
            .arg(format!("display_aspect_den={h}"))
            .arg(format!("frame_rate_num={}", p["num"]))
            .arg(format!("frame_rate_den={}", p["den"]));
            (c, false, false)
        };
        hide_window(&mut cmd);
        let mut child = cmd
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| e.to_string())?;
        let mut pipe = child.stdout.take().ok_or("Missing monitor pipe")?;
        let (tx, rx) = mpsc::sync_channel(8);
        let (p0_len, p1_len) = if nv12 {
            (w * h, w * h / 2)
        } else {
            (w * h * 4, 0)
        };
        let pool = FramePool::new(p0_len, p1_len);
        let reader_pool = pool.clone();
        thread::spawn(move || {
            loop {
                let mut planes = reader_pool.acquire();
                let n0 = read_exact_or_eof(&mut pipe, &mut planes[0]);
                if n0 < p0_len {
                    reader_pool.return_planes(planes);
                    break;
                }
                if p1_len > 0 {
                    let n1 = read_exact_or_eof(&mut pipe, &mut planes[1]);
                    if n1 < p1_len {
                        reader_pool.return_planes(planes);
                        break;
                    }
                }
                if tx.send(planes).is_err() {
                    break;
                }
            }
        });
        Ok(Self {
            child,
            rx,
            pool,
            nv12,
            captions_baked,
        })
    }
}

impl Drop for VideoReader {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

struct AudioReader {
    child: Child,
    rx: Receiver<Vec<u8>>,
}

impl AudioReader {
    fn open(p: &Value, start: u64, frames: u64, fps: f64) -> Result<Self, String> {
        let mut cmd = if p["ffmpeg_audio"].is_object() {
            let au = &p["ffmpeg_audio"];
            let bin = string(&au["bin"]);
            let seek_mode = string(&au["seek_mode"]);
            let base_in_sec = number(&au["base_in_sec"]);
            let start_sec = start as f64 / fps;
            let rem_sec = (frames.saturating_sub(start).max(1) as f64) / fps;
            let mut c = Command::new(bin);
            for arg in list(&au["args_before"]) {
                c.arg(string(arg));
            }
            if seek_mode == "input" {
                let seek_sec = base_in_sec + start_sec;
                if seek_sec > 1e-6 {
                    c.args(["-ss", &format!("{seek_sec:.6}")]);
                }
            }
            let start_sec_str = format!("{start_sec:.6}");
            let rem_sec_str = format!("{rem_sec:.6}");
            for arg in list(&au["args_after"]) {
                let raw = string(arg);
                if raw == "__ORCA_REMAINING_SEC__" {
                    c.arg(&rem_sec_str);
                } else if raw.contains("__ORCA_START_SEC__") {
                    c.arg(raw.replace("__ORCA_START_SEC__", &start_sec_str));
                } else {
                    c.arg(raw);
                }
            }
            c
        } else {
            let mut c = melt_command(p, start);
            c.args([
                "f=s16le",
                "acodec=pcm_s16le",
                "video_off=1",
                "channels=2",
                "frequency=48000",
            ]);
            c
        };
        hide_window(&mut cmd);
        let mut child = cmd
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| e.to_string())?;
        let mut pipe = child.stdout.take().ok_or("Missing monitor audio pipe")?;
        let (tx, rx) = mpsc::sync_channel(24);
        thread::spawn(move || {
            loop {
                let mut bytes = vec![0u8; 1920];
                let filled = read_exact_or_eof(&mut pipe, &mut bytes);
                if filled < 4 {
                    break;
                }
                bytes.truncate(filled / 4 * 4);
                if tx.send(bytes).is_err() || filled < 1920 {
                    break;
                }
            }
        });
        Ok(Self { child, rx })
    }
}

impl Drop for AudioReader {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn melt_command(p: &Value, start: u64) -> Command {
    let mut c = Command::new(string(&p["melt"]));
    if let Some(dir) = std::path::Path::new(string(&p["melt"])).parent() {
        c.env("MLT_REPOSITORY_DENY", "libmltladspa:libmltopenfx")
            .env("MLT_REPOSITORY", dir.join("lib/mlt"))
            .env("MLT_DATA", dir.join("share/mlt"))
            .env("MLT_PROFILES_PATH", dir.join("share/mlt/profiles"))
            .env("QT_PLUGIN_PATH", dir.join("lib/qt6"));
    }
    c.args([
        "-silent",
        string(&p["scene"]),
        &format!("in={start}"),
        "-consumer",
        "avformat:pipe:",
    ]);
    c
}

fn hide_window(cmd: &mut Command) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000);
    }
    #[cfg(not(windows))]
    let _ = cmd;
}

struct Playback {
    decoder_limit: u64,
    video: VideoReader,
    sound: Option<AudioReader>,
    output: Option<AudioOutput>,
    finished: bool,
    pushed: u64,
    started: Instant,
    since: Option<Instant>,
    offset: f64,
    start: u64,
    next: u64,
    paused_target: u64,
    last_progress: Instant,
    last_time: f64,
}

impl Playback {
    fn ensure_audio(&mut self, plan: &Value, frames: u64, fps: f64) -> Result<(), String> {
        if self.sound.is_some() || plan["audio"] != true {
            return Ok(());
        }
        let anchor = self.next.saturating_sub(1).max(self.start);
        self.start = anchor;
        self.offset = 0.0;
        self.last_time = 0.0;
        self.since = None;
        self.pushed = 0;
        self.finished = false;
        self.started = Instant::now();
        self.last_progress = Instant::now();
        let sound = AudioReader::open(plan, anchor, frames, fps)?;
        let spec = AudioOutputSpec::new(SampleFormat::I16, 48000, 2);
        let output = AudioOutput::open(spec).map_err(|e| format!("{e:?}"))?;
        self.sound = Some(sound);
        self.output = Some(output);
        Ok(())
    }

    fn drop_audio(&mut self) {
        self.sound = None;
        self.output = None;
        self.since = None;
        self.offset = 0.0;
        self.last_time = 0.0;
        self.pushed = 0;
        self.finished = false;
    }
}

pub struct Live {
    pub surface: NativeSurface,
    gpu: GpuPipeline,
    plan: Value,
    state: Option<Playback>,
    seek_at: Instant,
    start: u64,
    frames: u64,
    fps: f64,
    pub playing: bool,
    generation: u64,
    held_frame: Option<u64>,
    layers: Vec<(usize, Vec<u8>)>,
    ended: bool,
}

fn sync_active_layers(plan: &Value, cache: &mut Vec<(usize, Vec<u8>)>, frame: u64) {
    let cues = list(&plan["captions"]);
    let active =
        |c: &Value| frame >= number(&c["first"]) as u64 && frame < (number(&c["end"]) as u64);
    cache.retain(|(i, _)| active(&cues[*i]));
    for (i, _) in cues.iter().enumerate().filter(|(_, c)| active(c)) {
        if !cache.iter().any(|(k, _)| *k == i) {
            cache.push((i, Vec::new()));
        }
    }
}

fn paint(
    plan: &Value,
    cache: &mut Vec<(usize, Vec<u8>)>,
    frame: u64,
    pixels: &mut [u8],
) -> Result<(), String> {
    let w = number(&plan["width"]) as usize;
    let h = number(&plan["height"]) as usize;
    let cues = list(&plan["captions"]);
    let active =
        |c: &Value| frame >= number(&c["first"]) as u64 && frame < (number(&c["end"]) as u64);
    cache.retain(|(i, _)| active(&cues[*i]));
    for (i, cue) in cues.iter().enumerate().filter(|(_, c)| active(c)) {
        let b = &cue["box"];
        let [l, t, r, bottom] = [0, 1, 2, 3].map(|k: usize| number(&b[k]) as usize);
        if r > w || bottom > h || r <= l || bottom <= t {
            return Err("Invalid caption bounds".into());
        }
        if !cache.iter().any(|(k, _)| *k == i) {
            let bytes = std::fs::read(string(&cue["path"])).map_err(|e| e.to_string())?;
            if bytes.len() != (r - l) * (bottom - t) * 4 {
                return Err("Caption mask truncated".into());
            }
            cache.push((i, bytes));
        }
        let layer = &cache.iter().find(|(k, _)| *k == i).unwrap().1;
        for (y, row) in layer.chunks_exact((r - l) * 4).enumerate() {
            let from = ((t + y) * w + l) * 4;
            for (fg, bg) in row
                .as_chunks::<4>()
                .0
                .iter()
                .zip(pixels[from..from + row.len()].as_chunks_mut::<4>().0)
            {
                let a = fg[3] as u32;
                if a == 0 {
                    continue;
                }
                for ch in 0..3 {
                    bg[ch] = ((fg[ch] as u32 * a + bg[ch] as u32 * (255 - a) + 127) / 255) as u8;
                }
            }
        }
    }
    Ok(())
}

impl Live {
    pub fn new(plan: Value, at: f64, play: bool) -> Self {
        let fps = number(&plan["num"]) / number(&plan["den"]);
        let frames = number(&plan["frames"]) as u64;
        let captions_baked = plan["ffmpeg_live"]["captions_baked"] == true;
        let gpu = GpuPipeline::from_plan(&plan, captions_baked);
        Self {
            surface: NativeSurface::new(),
            gpu,
            plan,
            state: None,
            seek_at: Instant::now(),
            start: ((at * fps).round() as u64).min(frames.saturating_sub(1)),
            frames,
            fps,
            playing: play,
            generation: 0,
            held_frame: None,
            layers: vec![],
            ended: false,
        }
    }

    /// Renders the live video surface with GPU WGSL color grading & caption overlays attached.
    pub fn view(&self) -> El {
        self.gpu.wrap_surface(&self.surface)
    }

    /// True if GPU NV12 streaming or WGSL GPU shaders are active on this monitor.
    pub fn gpu_accelerated(&self) -> bool {
        self.gpu.is_active() || self.plan["ffmpeg_live"].is_object()
    }

    // Schedules can change without replacing a byte of the source stream.
    // Keep the decoder, paused frame, audio device and clock in that case.
    pub fn reschedule(&mut self, plan: &Value) -> Result<bool, String> {
        if self.plan == *plan {
            return Ok(true);
        }
        if !self.plan["ffmpeg_live"].is_object()
            || [
                "ffmpeg_live",
                "ffmpeg_audio",
                "audio",
                "num",
                "den",
                "frames",
                "width",
                "height",
            ]
            .iter()
            .any(|k| self.plan[*k] != plan[*k])
            || (plan["audio"] == true
                && plan["ffmpeg_audio"].is_null()
                && plan["scene"] != self.plan["scene"])
        {
            return Ok(false);
        }
        let at = self
            .state
            .as_ref()
            .map_or(self.start, |p| p.next.saturating_sub(1).max(p.start));
        let mut gpu = GpuPipeline::from_plan(plan, plan["ffmpeg_live"]["captions_baked"] == true);
        gpu.sync_frame(plan, at)?;
        self.layers.clear();
        sync_active_layers(plan, &mut self.layers, at);
        self.gpu = gpu;
        self.plan = plan.clone();
        Ok(true)
    }

    // An out-trim or audio edit need not re-decode a paused image. Keep it
    // only if both schedules map that frame to exactly the same decoder input.
    // On the next seek/play the fresh audio and frame limits take effect.
    pub fn refresh_at(&mut self, plan: &Value, time: f64) -> Result<bool, String> {
        if self.reschedule(plan)? {
            return Ok(true);
        }
        let frame = (time * self.fps).round() as u64;
        let at = self
            .held_frame
            .or_else(|| self.state.as_ref().and_then(|s| s.next.checked_sub(1)));
        if self.ended
            || (!self.playing && at != Some(frame))
            || frame >= number(&plan["frames"]) as u64
            || !self.plan["ffmpeg_live"].is_object()
            || ["width", "height", "num", "den", "ffmpeg_live"]
                .iter()
                .any(|k| self.plan[*k] != plan[*k])
        {
            return Ok(false);
        }
        let mut gpu = GpuPipeline::from_plan(plan, plan["ffmpeg_live"]["captions_baked"] == true);
        let frame = at.unwrap_or(frame);
        gpu.sync_frame(plan, frame)?;
        if self.playing {
            let Some(s) = &mut self.state else {
                return Ok(false);
            };
            let limit = number(&plan["frames"]) as u64;
            if limit > s.decoder_limit
                || self.frames == limit
                || self.plan["audio"] != plan["audio"]
                || self.plan["ffmpeg_live"]["seek_mode"] != "input"
                || frame + 2 >= self.frames.min(limit)
            {
                return Ok(false);
            }
            if plan["audio"] == true {
                let old = &self.plan["ffmpeg_audio"]["tail_key"];
                let at = (s.start as f64 / self.fps * 48000.).round() as u64 + s.pushed;
                let end = (limit as f64 / self.fps * 48000.).round() as u64;
                let old_end = (self.frames as f64 / self.fps * 48000.).round() as u64;
                if old.is_null()
                    || old != &plan["ffmpeg_audio"]["tail_key"]
                    || s.finished
                    || at + 2400 >= end.min(old_end)
                    || s.since.is_none()
                {
                    return Ok(false);
                }
                // Retain the audio device and queued samples. Start the new
                // tail at the first unqueued sample, correctly timing its fade.
                let sound = AudioReader::open(plan, at, end, 48000.)?;
                if let Some(previous) = s.sound.replace(sound) {
                    thread::spawn(move || drop(previous));
                }
            }
        }
        self.layers.clear();
        sync_active_layers(plan, &mut self.layers, frame);
        self.gpu = gpu;
        self.plan = plan.clone();
        self.frames = number(&plan["frames"]) as u64;
        if !self.playing {
            self.state = None;
            self.held_frame = Some(frame);
            self.start = frame;
        }
        Ok(true)
    }

    pub fn follow(&mut self, time: f64) {
        if let Some(state) = &mut self.state {
            state.paused_target = ((time * self.fps).round() as u64)
                .clamp(state.start, self.frames.saturating_sub(1));
        }
    }

    pub fn seek(&mut self, time: f64, fast: bool) {
        self.held_frame = None;
        self.ended = false;
        self.playing = false;
        let target = ((time * self.fps).round() as u64).min(self.frames.saturating_sub(1));
        // Instant forward frame-step: when paused with an already-hot video reader,
        // drain 1..=4 buffered frames without killing and respawning FFmpeg.
        if !fast
            && let Some(s) = &mut self.state
            && s.next > s.start
        {
            let current = s.next.saturating_sub(1);
            if target == current {
                s.paused_target = target;
                return;
            }
            if target > current && target <= current + MAX_INSTANT_STEP_FRAMES {
                s.drop_audio();
                s.paused_target = target;
                s.started = Instant::now();
                self.start = target;
                return;
            }
        }
        self.state = None;
        self.start = target;
        self.seek_at = Instant::now() + Duration::from_millis(if fast { 60 } else { 0 });
    }

    pub fn toggle(&mut self) {
        self.held_frame = None;
        self.ended = false;
        if self.playing {
            if let Some(s) = &mut self.state {
                if let Some(out) = &s.output {
                    out.pause();
                }
                if let Some(ts) = s.since.take() {
                    s.offset += ts.elapsed().as_secs_f64();
                }
                s.paused_target = s.next.saturating_sub(1).max(s.start);
            }
        } else if let Some(s) = &mut self.state {
            if s.sound.is_none() {
                s.start = s.next.saturating_sub(1).max(s.start);
                s.offset = 0.0;
                s.last_time = 0.0;
                s.since = None;
            }
            s.last_progress = Instant::now();
            s.started = Instant::now();
        }
        self.playing = !self.playing;
    }

    pub fn tick(&mut self, volume: f32) -> Result<Option<f64>, String> {
        if self.state.is_none() {
            if Instant::now() < self.seek_at {
                return Ok(None);
            }
            let video = VideoReader::open(&self.plan, self.start, self.frames, self.fps)?;
            let mut playback = Playback {
                decoder_limit: self.frames,
                video,
                sound: None,
                output: None,
                finished: false,
                pushed: 0,
                started: Instant::now(),
                since: None,
                offset: 0.,
                start: self.start,
                next: self.start,
                paused_target: self.start,
                last_progress: Instant::now(),
                last_time: 0.,
            };
            // Lazy audio: only open audio reader/device when actively playing.
            if self.playing {
                playback.ensure_audio(&self.plan, self.frames, self.fps)?;
            }
            self.state = Some(playback);
        }
        let s = self.state.as_mut().unwrap();
        if self.playing {
            s.ensure_audio(&self.plan, self.frames, self.fps)?;
        }
        let mut buffered = true;
        if self.playing
            && let (Some(out), Some(audio)) = (&s.output, &mut s.sound)
        {
            out.set_volume(volume);
            while !s.finished
                && out.free_bytes() >= 1920
                && out.position().queued_frames() < MAX_QUEUED_AUDIO_FRAMES
            {
                match audio.rx.try_recv() {
                    Ok(pcm) => {
                        if out.push_bytes(&pcm).ok() != Some(pcm.len()) {
                            return Err("Audio buffer failed".into());
                        }
                        s.pushed += (pcm.len() / 4) as u64;
                    }
                    Err(TryRecvError::Empty) => break,
                    Err(TryRecvError::Disconnected) => {
                        if s.pushed == 0 {
                            return Err("No monitor audio".into());
                        }
                        s.finished = true;
                    }
                }
            }
            // AAC and video durations often differ by a fraction of a second.
            // The device clock stops at the last submitted sample. Pad a
            // successfully decoded short stream through the last video frame
            // (plus one device buffer) so it cannot strand the playhead.
            if s.finished {
                if let Some(status) = audio.child.try_wait().map_err(|e| e.to_string())?
                    && !status.success()
                {
                    return Err("Preview audio decoder failed".into());
                }
                let end = ((self.frames - s.start) as f64 / self.fps * 48000.).ceil() as u64 + 1920;
                while s.pushed < end
                    && out.free_bytes() >= 1920
                    && out.position().queued_frames() < MAX_QUEUED_AUDIO_FRAMES
                {
                    if out.push_bytes(&[0u8; 1920]).ok() != Some(1920) {
                        return Err("Audio tail buffer failed".into());
                    }
                    s.pushed += 480;
                }
            }
            // OS accepted_frames() stays zero until play starts. Count the
            // application's queued samples while prebuffering instead.
            buffered = s.finished || s.pushed >= 2880;
        }
        let elapsed = match s.since {
            None => s.last_time,
            Some(ts) => s
                .output
                .as_ref()
                .map_or(s.offset + ts.elapsed().as_secs_f64(), |o| {
                    o.heard_duration().as_secs_f64()
                }),
        };
        if elapsed > s.last_time {
            s.last_progress = Instant::now();
        }
        s.last_time = elapsed;
        let target = if self.playing {
            (s.start + (elapsed * self.fps).floor() as u64).min(self.frames.saturating_sub(1))
        } else {
            s.paused_target.min(self.frames.saturating_sub(1))
        };
        let mut latest: Option<[Vec<u8>; 2]> = None;
        while s.next <= target {
            match s.video.rx.try_recv() {
                Ok(buf) => {
                    if let Some(prev) = latest.replace(buf) {
                        s.video.pool.return_planes(prev);
                    }
                    s.next += 1;
                }
                Err(TryRecvError::Empty) => break,
                Err(TryRecvError::Disconnected) => return Err("Video pipe ended early".into()),
            }
        }
        if let Some(mut planes) = latest {
            let frame_idx = s.next - 1;
            let w = number(&self.plan["width"]) as usize;
            let h = number(&self.plan["height"]) as usize;
            self.generation += 1;
            let _ = self.gpu.sync_frame(&self.plan, frame_idx)?;
            if s.video.nv12 {
                sync_active_layers(&self.plan, &mut self.layers, frame_idx);
                self.surface.push_bytes_with_recycler(
                    ByteFrame {
                        width: w as u32,
                        height: h as u32,
                        format: Format::Nv12Video,
                        color: ColorInfo::default(),
                        planes,
                    },
                    self.generation,
                    s.video.pool.clone(),
                )?;
            } else {
                if !s.video.captions_baked && !self.gpu.handles_captions() {
                    paint(&self.plan, &mut self.layers, frame_idx, &mut planes[0])?;
                } else {
                    sync_active_layers(&self.plan, &mut self.layers, frame_idx);
                }
                self.surface.push_bytes_with_recycler(
                    ByteFrame {
                        width: w as u32,
                        height: h as u32,
                        format: Format::Bgrx,
                        color: ColorInfo::default(),
                        planes,
                    },
                    self.generation,
                    s.video.pool.clone(),
                )?;
            }
        }
        if s.next <= target && !self.playing {
            if s.started.elapsed() > Duration::from_secs(6) {
                return Err(format!("Preview timeout, frame {}", s.next));
            }
            return Ok(None);
        }
        if s.next == s.start || (self.playing && !buffered) {
            if s.started.elapsed() > Duration::from_secs(6) {
                return Err(format!(
                    "Preview timeout, frame {} audio {}",
                    s.next, s.pushed
                ));
            }
            return Ok(None);
        }
        if self.playing && s.since.is_none() {
            if let Some(out) = &s.output {
                out.play();
            }
            s.since = Some(Instant::now());
            s.last_progress = Instant::now();
        }
        let time = if self.playing {
            s.start as f64 / self.fps + elapsed
        } else {
            s.next.saturating_sub(1) as f64 / self.fps
        };
        let duration = self.frames as f64 / self.fps;
        if self.playing && s.next >= self.frames && time >= duration - 0.002 {
            self.playing = false;
            self.ended = true;
            self.state = None;
            self.start = 0;
            return Ok(Some(duration));
        }
        if self.playing && s.last_progress.elapsed() > Duration::from_secs(3) {
            return Err("Monitor clock stalled".into());
        }
        Ok(Some(time))
    }

    pub fn needs_tick(&self) -> bool {
        !self.ended
            && self.held_frame.is_none()
            && (self.playing
                || self
                    .state
                    .as_ref()
                    .is_none_or(|s| s.next <= s.paused_target))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    #[ignore = "requires playback fixture"]
    fn update_during_play_and_pause() {
        let mut plan: Value = serde_json::from_slice(
            &std::fs::read(std::env::var("ORCA_LIVE_FIXTURE").unwrap()).unwrap(),
        )
        .unwrap();
        let mut current = Live::new(plan.clone(), 1.2, true);
        let start = Instant::now();
        while current.tick(0.).unwrap().is_none() {
            assert!(start.elapsed().as_secs() < 8);
            thread::sleep(Duration::from_millis(4));
        }
        let pid = current.state.as_ref().unwrap().video.child.id();
        let captions = plan["captions"].take();
        for i in 0..20 {
            plan["gpu_grades"][0]["brightness"] = Value::from(0.5 + i as f64 / 100.);
            assert!(current.reschedule(&plan).unwrap());
            assert!(current.playing && current.layers.is_empty());
            assert_eq!(current.state.as_ref().unwrap().video.child.id(), pid);
            current.tick(0.).unwrap();
            thread::sleep(Duration::from_millis(9));
        }
        current.toggle();
        let generation = current.generation;
        plan["captions"] = captions;
        assert!(current.reschedule(&plan).unwrap());
        assert!(!current.layers.is_empty() && !current.playing);
        assert_eq!(current.generation, generation);
        plan["frames"] = Value::from(120);
        assert!(!current.reschedule(&plan).unwrap());
    }

    // Exercise the real decoder, audio clock, renderer, GPU readback and timed
    // layers. This checks compositor deadlines, independent of display refresh.
    #[test]
    #[ignore = "requires ORCA_LIVE_FIXTURE and a GPU"]
    fn rendered_playback() {
        use rune::{
            Env, Runtime,
            render::{Gpu, OFFSCREEN_FORMAT, Offscreen, Renderer},
        };
        let plan: Value = serde_json::from_slice(
            &std::fs::read(std::env::var("ORCA_LIVE_FIXTURE").unwrap()).unwrap(),
        )
        .unwrap();
        let (w, h) = (
            number(&plan["width"]) as u32,
            number(&plan["height"]) as u32,
        );
        let gpu = Gpu::try_new(rune::gpu::Instance::default(), None).unwrap();
        let mut renderer = Renderer::new(&gpu.device, OFFSCREEN_FORMAT);
        renderer.set_sync_element_shaders(true);
        let target = Offscreen::new(&gpu.device, w, h);
        let mut rt = Runtime::new(
            Live::new(plan, 0., false),
            |s, _| rune::col().w_full().h_full().child(s.view()),
            (w as f32, h as f32),
            Env {
                scale: 1.,
                system_dark: true,
            },
        );
        while rt.state.needs_tick() {
            if rt.state.tick(0.).unwrap().is_none() {
                thread::sleep(Duration::from_millis(2));
            }
        }
        rt.frame(0.);
        renderer.render_runtime_to_offscreen(&gpu.device, &gpu.queue, &target, &mut rt);
        assert_eq!(target.read(&gpu.device).len(), (w * h * 4) as usize);
        rt.state.toggle();
        let fps = rt.state.fps;
        let duration = rt.state.frames as f64 / fps;
        let mut generation = rt.state.generation;
        let mut max_late = 0_f64;
        let mut late = 0;
        let mut timed = 0;
        let mut audio = false;
        let start = Instant::now();
        while rt.state.playing && start.elapsed().as_secs_f64() < duration + 15. {
            rt.state.tick(0.).unwrap();
            if rt.state.generation == generation {
                thread::sleep(Duration::from_millis(2));
                continue;
            }
            rt.invalidate();
            rt.frame(1. / fps);
            renderer.render_runtime_to_offscreen(&gpu.device, &gpu.queue, &target, &mut rt);
            let pixels = target.read(&gpu.device);
            assert_eq!(pixels.len(), (w * h * 4) as usize);
            timed += usize::from(!rt.state.layers.is_empty());
            if let Some(state) = &rt.state.state
                && let Some(out) = &state.output
            {
                audio = true;
                let delay = out.heard_duration().as_secs_f64()
                    - (state.next - 1 - state.start) as f64 / fps;
                max_late = max_late.max(delay);
                late += u64::from(delay > 0.040);
            }
            generation = rt.state.generation;
            if generation.is_multiple_of(1800) {
                println!(
                    "rendered {generation} in {:?}, late {late}",
                    start.elapsed()
                );
            }
        }
        println!(
            "rendered={generation}/{} elapsed={:.3}s max_audio_lead_ms={:.1} late_over_40ms={late} caption_frames={timed}",
            rt.state.frames,
            start.elapsed().as_secs_f64(),
            max_late * 1000.
        );
        assert!(!rt.state.playing && timed > 0 && audio);
        assert!(generation * 100 > rt.state.frames * 99);
    }

    #[test]
    fn frame_pool_recycles_without_reallocating() {
        let pool = FramePool::new(1024, 512);
        let planes = pool.acquire();
        let p0_ptr = planes[0].as_ptr();
        let p1_ptr = planes[1].as_ptr();
        pool.recycle(planes);
        let reused = pool.acquire();
        assert_eq!(reused[0].as_ptr(), p0_ptr);
        assert_eq!(reused[1].as_ptr(), p1_ptr);
        assert_eq!(reused[0].len(), 1024);
        assert_eq!(reused[1].len(), 512);
    }

    #[test]
    #[ignore = "requires ORCA_LIVE_FIXTURE and a working audio output"]
    fn stream_timeline() {
        let path = std::env::var("ORCA_LIVE_FIXTURE").unwrap();
        let plan: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        let mut live = Live::new(plan, 0., true);
        let t = Instant::now();
        let duration = live.frames as f64 / live.fps;
        let mut ready = None;
        let mut caption = false;
        while live.playing && t.elapsed().as_secs_f64() < duration + 12. {
            if live.tick(0.).unwrap().is_some() {
                ready.get_or_insert_with(|| t.elapsed().as_secs_f64());
                caption |= !live.layers.is_empty();
            }
            thread::sleep(Duration::from_millis(5));
        }
        let elapsed = t.elapsed().as_secs_f64() - ready.unwrap();
        println!(
            "first={:.3} playback={:.3} submitted={}/{} caption={}",
            ready.unwrap(),
            elapsed,
            live.generation,
            live.frames,
            caption
        );
        assert!(caption && !live.playing && (duration - elapsed).abs() < 0.4);
        assert!(live.generation > live.frames * 8 / 10);
        live.seek(1.5, false);
        let then = Instant::now();
        while live.needs_tick() && then.elapsed().as_secs() < 6 {
            live.tick(0.).unwrap();
            thread::sleep(Duration::from_millis(5));
        }
        assert!(!live.layers.is_empty() && !live.needs_tick());
        // Instant forward frame-step while paused!
        let step_start = Instant::now();
        live.seek(1.5 + 1.0 / live.fps, false);
        while live.needs_tick() && step_start.elapsed().as_secs() < 2 {
            live.tick(0.).unwrap();
            thread::sleep(Duration::from_millis(1));
        }
        assert!(step_start.elapsed() < Duration::from_millis(200));
        live.toggle();
        assert!(live.playing);
        live.toggle();
        assert!(!live.playing);
    }
}
