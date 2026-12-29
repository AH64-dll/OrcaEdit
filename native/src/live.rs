//! Bounded GPU FFmpeg (NV12) and MLT frame/PCM readers. The editor never waits on a media pipe.
use crate::{list, number, string};
use rune::native_surface::{ByteFrame, ColorInfo, Format};
use rune::{AudioOutput, AudioOutputSpec, NativeSurface, SampleFormat};
use serde_json::Value;
use std::{
    io::Read,
    process::{Child, Command, Stdio},
    sync::mpsc::{self, Receiver, TryRecvError},
    thread,
    time::{Duration, Instant},
};

struct Reader {
    child: Child,
    rx: Receiver<Vec<u8>>,
    nv12: bool,
    captions_baked: bool,
}

impl Reader {
    fn open(p: &Value, start: u64, frames: u64, fps: f64, audio: bool) -> Result<Self, String> {
        let (w, h) = (number(&p["width"]) as usize, number(&p["height"]) as usize);
        let use_ffmpeg = !audio && p["ffmpeg_live"].is_object();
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
            if audio {
                c.args([
                    "f=s16le",
                    "acodec=pcm_s16le",
                    "video_off=1",
                    "channels=2",
                    "frequency=48000",
                ]);
            } else {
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
            }
            (c, false, false)
        };
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x08000000);
        }
        let mut child = cmd
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| e.to_string())?;
        let mut pipe = child.stdout.take().ok_or("Missing monitor pipe")?;
        let (tx, rx) = mpsc::sync_channel(if audio { 24 } else { 8 });
        let size = if audio {
            1920
        } else if nv12 {
            w * h * 3 / 2
        } else {
            w * h * 4
        };
        thread::spawn(move || {
            loop {
                let mut bytes = vec![0u8; size];
                let mut filled = 0;
                while filled < size {
                    match pipe.read(&mut bytes[filled..]) {
                        Ok(0) | Err(_) => break,
                        Ok(n) => filled += n,
                    }
                }
                if filled < size && (!audio || filled < 4) {
                    break;
                }
                if audio {
                    bytes.truncate(filled / 4 * 4);
                }
                if tx.send(bytes).is_err() || filled < size {
                    break;
                }
            }
        });
        Ok(Self {
            child,
            rx,
            nv12,
            captions_baked,
        })
    }
}
impl Drop for Reader {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

struct Playback {
    video: Reader,
    sound: Option<Reader>,
    output: Option<AudioOutput>,
    finished: bool,
    pushed: u64,
    started: Instant,
    since: Option<Instant>,
    offset: f64,
    start: u64,
    next: u64,
    last_progress: Instant,
    last_time: f64,
}

pub struct Live {
    pub surface: NativeSurface,
    plan: Value,
    state: Option<Playback>,
    seek_at: Instant,
    start: u64,
    frames: u64,
    fps: f64,
    pub playing: bool,
    generation: u64,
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
                .chunks_exact(4)
                .zip(pixels[from..from + row.len()].chunks_exact_mut(4))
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
        Self {
            surface: NativeSurface::new(),
            plan,
            state: None,
            seek_at: Instant::now(),
            start: ((at * fps).round() as u64).min(frames.saturating_sub(1)),
            frames,
            fps,
            playing: play,
            generation: 0,
            layers: vec![],
            ended: false,
        }
    }
    pub fn seek(&mut self, time: f64, fast: bool) {
        self.ended = false;
        self.state = None;
        self.playing = false;
        self.start = ((time * self.fps).round() as u64).min(self.frames.saturating_sub(1));
        self.seek_at = Instant::now() + Duration::from_millis(if fast { 60 } else { 0 });
    }
    pub fn toggle(&mut self) {
        self.ended = false;
        if self.playing {
            if let Some(s) = &mut self.state {
                if let Some(out) = &s.output {
                    out.pause();
                }
                if let Some(ts) = s.since.take() {
                    s.offset += ts.elapsed().as_secs_f64();
                }
            }
        } else if let Some(s) = &mut self.state {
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
            let video = Reader::open(&self.plan, self.start, self.frames, self.fps, false)?;
            let sound = if self.plan["audio"] == true {
                Some(Reader::open(
                    &self.plan,
                    self.start,
                    self.frames,
                    self.fps,
                    true,
                )?)
            } else {
                None
            };
            let output = if sound.is_some() {
                let spec = AudioOutputSpec::new(SampleFormat::I16, 48000, 2);
                Some(AudioOutput::open(spec).map_err(|e| format!("{e:?}"))?)
            } else {
                None
            };
            self.state = Some(Playback {
                video,
                sound,
                output,
                finished: false,
                pushed: 0,
                started: Instant::now(),
                since: None,
                offset: 0.,
                start: self.start,
                next: self.start,
                last_progress: Instant::now(),
                last_time: 0.,
            });
        }
        let s = self.state.as_mut().unwrap();
        let mut buffered = true;
        if let (Some(out), Some(audio)) = (&s.output, &s.sound) {
            out.set_volume(volume);
            while !s.finished
                && out.free_bytes() >= 1920
                && s.pushed.saturating_sub(out.heard_frames()) < 12000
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
        let target =
            (s.start + (elapsed * self.fps).floor() as u64).min(self.frames.saturating_sub(1));
        let mut latest = None;
        while s.next <= target {
            match s.video.rx.try_recv() {
                Ok(buf) => {
                    latest = Some(buf);
                    s.next += 1;
                }
                Err(TryRecvError::Empty) => break,
                Err(TryRecvError::Disconnected) => return Err("Video pipe ended early".into()),
            }
        }
        if let Some(mut bytes) = latest {
            let frame_idx = s.next - 1;
            let w = number(&self.plan["width"]) as usize;
            let h = number(&self.plan["height"]) as usize;
            self.generation += 1;
            if s.video.nv12 {
                // Captions and overlays are already composited in GPU/YUV space.
                sync_active_layers(&self.plan, &mut self.layers, frame_idx);
                let y_len = w * h;
                let uv = bytes.split_off(y_len);
                self.surface.push_bytes(
                    ByteFrame {
                        width: w as u32,
                        height: h as u32,
                        format: Format::Nv12Video,
                        color: ColorInfo::default(),
                        planes: [bytes, uv],
                    },
                    self.generation,
                )?;
            } else {
                if !s.video.captions_baked {
                    paint(&self.plan, &mut self.layers, frame_idx, &mut bytes)?;
                } else {
                    sync_active_layers(&self.plan, &mut self.layers, frame_idx);
                }
                self.surface.push_bytes(
                    ByteFrame {
                        width: w as u32,
                        height: h as u32,
                        format: Format::Bgrx,
                        color: ColorInfo::default(),
                        planes: [bytes, Vec::new()],
                    },
                    self.generation,
                )?;
            }
        }
        if s.next == s.start || !buffered {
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
        let time = s.start as f64 / self.fps + elapsed;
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
        !self.ended && (self.playing || self.state.as_ref().is_none_or(|s| s.next == s.start))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    #[ignore = "requires ORCA_LIVE_FIXTURE and the local Windows media runtime"]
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
        live.toggle();
        assert!(live.playing);
        live.toggle();
        assert!(!live.playing);
    }
}
