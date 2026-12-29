#![forbid(unsafe_code)]
#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]

mod bridge;
mod capture;
mod live;
mod shader;
mod ui;

use bridge::Bridge;
use rune::{AppSpec, FileDialogOptions, Key, KeyEvent, Player, PlayerState, TextEdit, Tx, Waker};
use serde_json::{Value, json};
use std::time::{Duration, Instant};

fn string(v: &Value) -> &str {
    v.as_str().unwrap_or("")
}
fn number(v: &Value) -> f64 {
    v.as_f64().unwrap_or(0.)
}
fn list(v: &Value) -> &[Value] {
    v.as_array().map(Vec::as_slice).unwrap_or_default()
}

#[derive(Default, PartialEq, Eq, Copy, Clone)]
enum Panel {
    #[default]
    Clip,
    Agent,
    Guide,
    Export,
}

#[derive(Default, Clone, Copy, PartialEq, Eq)]
enum Workspace {
    #[default]
    Edit,
    Graphics,
    Code,
}
#[derive(Default, Clone, Copy, PartialEq, Eq)]
enum Library {
    #[default]
    Media,
    Layers,
    Captions,
    History,
}
#[derive(Default)]
struct Mark {
    tool: String,
    start: Option<f64>,
    points: Vec<[f64; 3]>,
    pixels: Vec<(f32, f32)>,
    animate: bool,
    voice: bool,
    recording: bool,
    object: String,
    delete_id: String,
}
#[derive(Default)]
struct Guide {
    choices: Value,
    selected: Vec<String>,
    defaults: Vec<String>,
    private: bool,
    search: TextEdit,
    global: TextEdit,
    preview: String,
    custom: TextEdit,
    filename: String,
}
fn remap_cursor(old: &Value, new: &Value, time: f64) -> f64 {
    let clips = |p: &Value| {
        list(&p["tracks"])
            .iter()
            .flat_map(|t| list(&t["clips"]))
            .cloned()
            .collect::<Vec<_>>()
    };
    let target = clips(new);
    if let Some(previous) = clips(old)
        .iter()
        .find(|c| number(&c["start"]) <= time && time < number(&c["start"]) + number(&c["length"]))
    {
        let source = time - number(&previous["start"]) + number(&previous["source"]);
        if let Some(current) = target
            .iter()
            .filter(|c| {
                c["hash"] == previous["hash"]
                    && !string(&c["hash"]).is_empty()
                    && number(&c["source"]) <= source
                    && source < number(&c["source"]) + number(&c["length"])
            })
            .min_by_key(|c| {
                (
                    c["id"] != previous["id"],
                    ((number(&c["start"]) - time).abs() * 1000.) as u64,
                )
            })
        {
            return source - number(&current["source"]) + number(&current["start"]);
        }
        if let Some(next) = target
            .iter()
            .filter(|c| number(&c["start"]) >= time)
            .min_by(|a, b| number(&a["start"]).total_cmp(&number(&b["start"])))
        {
            return number(&next["start"]);
        }
    }
    time.min(number(&new["duration"]))
}

#[derive(Default)]
struct Editor {
    bridge: Option<Bridge>,
    waker: Option<Waker>,
    project: Value,
    selected: String,
    cursor: f64,
    panel: Panel,
    proposal: Value,
    memory: TextEdit,
    guide: Guide,
    chat: TextEdit,
    agent_mode: String,
    share_media: bool,
    inverse: Value,
    refresh_monitor: bool,
    prepared: Option<(live::Live, f64, f64)>,
    remap: Option<(f64, f64)>,
    guide_rev: Value,
    player: Option<Player>,
    monitor: Option<live::Live>,
    cpu_only: bool,
    playing: bool,
    autoplay: bool,
    status: String,
    error: bool,
    rendering: String,
    pending: std::collections::VecDeque<String>,
    next_poll: Option<Instant>,
    output: String,
    high_quality: bool,
    minimal: bool,
    library_hidden: bool,
    desk: bool,
    help: bool,
    full: bool,
    volume: f32,
    zoom: f32,
    library: Library,
    library_menu: bool,
    workspace: Workspace,
    note: TextEdit,
    mark: Mark,
    studio: Value,
    source: TextEdit,
    draft: TextEdit,
    images: Option<rune::ImageCache>,
    logo: Option<rune::Image>,
    frame: Option<rune::Image>,
}

impl Editor {
    fn switch_theme(&mut self, minimal: bool) {
        self.minimal = minimal;
        self.help = false;
        if self.waker.is_some()
            && rune::prefs::Prefs::open("org.orcaeditor.Rune")
                .set("minimal", &minimal)
                .is_err()
        {
            self.fail("Could not save the theme preference.");
        }
    }
    fn choose_workspace(&mut self, workspace: Workspace) {
        self.workspace = workspace;
        if workspace != Workspace::Edit && !self.project.is_null() {
            if workspace == Workspace::Graphics {
                self.library = Library::Layers;
                self.library_hidden = false;
            }
            if self.studio.is_null() {
                self.act("studio_read");
            }
        }
    }
    fn duration(&self) -> f64 {
        number(&self.project["duration"])
    }
    fn clip(&self) -> Option<&Value> {
        list(&self.project["tracks"])
            .iter()
            .flat_map(|t| list(&t["clips"]))
            .find(|c| c["id"] == self.selected)
    }
    fn fail(&mut self, message: impl Into<String>) {
        self.error = true;
        self.status = message.into();
    }
    fn send(&mut self, mut request: Value) {
        let action = string(&request["action"]).to_string();
        if !self.rendering.is_empty()
            && (self.rendering != "export" || matches!(action.as_str(), "new" | "open" | "export"))
            && !matches!(action.as_str(), "poll" | "cancel" | "disconnect" | "stop")
        {
            self.fail("Finish or cancel the current render first.");
            return;
        }
        if self.pending.iter().any(|p| p != "poll")
            && !matches!(action.as_str(), "disconnect" | "stop")
        {
            return;
        }
        if action == "preview" {
            request["interactive"] = json!(true);
        }
        if request["revision"].is_null() {
            request["revision"] = self.project["revision"].clone();
        }
        if let Some(bridge) = &self.bridge
            && bridge.requests.send(request).is_ok()
        {
            self.pending.push_back(action.clone());
            if action != "poll" {
                self.error = false;
                self.status = match action.as_str() {
                    "import" => "Importing media…",
                    "open" => "Opening project…",
                    "new" => "Creating project…",
                    "export" => "Preparing export…",
                    "preview" => "Preparing preview…",
                    _ => "Working…",
                }
                .into();
            }
        } else {
            self.fail("The editing engine is unavailable. Restart Orca.")
        }
    }
    fn act(&mut self, action: &str) {
        self.send(
            json!({"action":action,"time":self.cursor,"id":self.selected,"live":action=="preview"}),
        );
    }
    fn seek(&mut self, t: f64, fast: bool) {
        self.cursor = t.clamp(0., self.duration());
        self.remap = None;
        if let Some((next, old, new)) = &mut self.prepared {
            *old = self.cursor;
            *new = self.cursor;
            next.seek(self.cursor, fast);
        }
        if let Some(live) = &mut self.monitor {
            live.seek(self.cursor, fast);
            self.playing = false;
        }
        if let Some(p) = &self.player {
            p.pause();
            self.playing = false;
            if fast {
                p.seek_fast(self.cursor)
            } else {
                p.seek(self.cursor)
            }
        }
    }
    fn toggle(&mut self) {
        if self.duration() <= 0. {
            return;
        }
        if let Some(live) = &mut self.monitor {
            live.toggle();
            self.playing = live.playing;
        } else if let Some(p) = &self.player {
            if p.is_playing() {
                p.pause();
                self.playing = false;
                self.cursor = p.time();
            } else {
                if self.cursor >= self.duration() || p.state() == PlayerState::Ended {
                    p.seek(0.);
                    self.cursor = 0.;
                }
                p.play();
                self.playing = true;
            }
        } else if self.rendering.is_empty() {
            self.autoplay = true;
            self.act("preview");
        }
    }
    fn step(&mut self, frames: f64) {
        let fps = number(&self.project["fps"]).max(1.);
        self.seek(((self.cursor * fps).round() + frames) / fps, false);
    }
    fn update(&mut self, mut data: Value, tx: &mut Tx) {
        let action = self.pending.pop_front().unwrap_or_default();
        if let Some(e) = data["error"].as_str() {
            if action == "preview" && e.contains("stale graph revision") {
                self.next_poll = None;
                return;
            }
            self.fail(e);
            if action == "poll" || action == "cancel" {
                self.rendering.clear();
            }
            self.autoplay = false;
            return;
        }
        if data["choices"].is_array() {
            self.guide.choices = data["choices"].take();
        }
        if action == "message" {
            self.chat.clear();
        }
        if data["inverse"].is_object() {
            self.inverse = data["inverse"].take();
        }
        if let Some(value) = data["voice"].as_bool() {
            self.mark.voice = value;
        }
        if let Some(value) = data["recording"].as_bool() {
            self.mark.recording = value;
        }
        if let Some(t) = data["transcript"].as_str() {
            self.note = TextEdit::new(t);
        }
        if action == "note" || action == "reply_note" || action == "transcript" {
            self.note.clear();
            if action == "note" {
                self.mark = Mark::default();
            }
        }
        if data["studio"].is_object() {
            self.studio = data["studio"].take();
            self.source = TextEdit::new(string(&self.studio["source"]));
            self.status = string(&self.studio["source_error"]).to_owned();
            self.error = !self.status.is_empty();
        }
        if let Some(job) = data["rendering"].as_str() {
            if self.rendering.is_empty() {
                self.next_poll = None;
            }
            self.rendering = job.into();
            self.status = if job == "preview" {
                "Rendering timeline preview…"
            } else {
                "Rendering and verifying export…"
            }
            .into();
        } else if action == "poll" || action == "cancel" {
            self.rendering.clear();
        }
        if let Some(msg) = data["message"].as_str() {
            self.error = false;
            self.status = msg.into();
        }
        if let Some(path) = data["export"].as_str() {
            self.output = path.into();
        }
        if let Some(cfg) = data["config"].as_str() {
            tx.copy_then(cfg, |s: &mut Editor, result, _| match result {
                Ok(()) => s.status = "Agent configuration or watched folder path copied.".into(),
                Err(e) => s.fail(format!("Could not copy configuration. {e:?}")),
            });
        }
        if data["project"].is_object() {
            let new = data["project"]["path"] != self.project["path"];
            let changed = new || data["project"]["revision"] != self.project["revision"];
            if changed {
                self.inverse = Value::Null;
                self.prepared = None;
                self.proposal = Value::Null;
                self.refresh_monitor = !new
                    && number(&data["project"]["duration"]) > 0.
                    && string(&data["project"]["problem"]).is_empty();
                let mapped = remap_cursor(&self.project, &data["project"], self.cursor);
                self.remap = self.refresh_monitor.then_some((self.cursor, mapped));
                if !self.playing {
                    self.cursor = mapped;
                    self.remap = None;
                }
            }
            if new || data["offline"] == true || number(&data["project"]["duration"]) <= 0. {
                self.monitor = None;
                self.player = None;
                self.playing = false;
                self.autoplay = false;
                self.proposal = Value::Null;
            }
            if action == "relink" && number(&data["project"]["duration"]) > 0. {
                self.refresh_monitor = true;
            }
            if new {
                self.mark = Mark::default();
                self.chat.clear();
                self.agent_mode = "review".into();
                self.share_media = false;
                self.panel = Panel::Clip;
                self.selected.clear();
                self.cursor = 0.;
                self.output.clear();
                self.studio = Value::Null;
                self.source.clear();
                self.note.clear();
                self.draft.clear();
                self.workspace = Workspace::Edit;
                self.library = Library::Media;
                self.zoom = 1.;
            }
            self.project = data["project"].take();
            if changed && !new && self.source.text.as_str() == string(&self.studio["source"])
                || action == "studio_apply"
            {
                self.studio = Value::Null;
                if self.workspace != Workspace::Edit
                    || matches!(self.library, Library::Captions | Library::Layers)
                {
                    self.act("studio_read");
                }
            }
            if action == "studio_caption" || action == "studio_text" {
                self.draft.clear();
            }
            self.cursor = self.cursor.min(self.duration());
            if self.clip().is_none() {
                self.selected.clear();
            }
            if new || matches!(action.as_str(), "guidance" | "defaults" | "refresh") {
                let g = &self.project["guidance"];
                self.guide_rev = g["revision"].clone();
                self.memory = TextEdit::new(string(&g["guidance"]["memory"]));
                let local = &g["guidance"];
                let defaults = &self.project["defaults"]["guidance"];
                self.guide.global = TextEdit::new(string(&defaults["memory"]));
                self.guide.defaults = list(&defaults["skills"])
                    .iter()
                    .map(|v| string(v).to_string())
                    .collect();
                self.guide.private = local["exclude_global"] == true;
                self.guide.selected = list(&local["skills"])
                    .iter()
                    .map(|v| string(v).to_string())
                    .collect();
                let old = string(&local["skill"]);
                if !matches!(old, "" | "none" | "custom") {
                    self.guide.selected.push(old.into());
                }
                self.guide.custom = TextEdit::new(string(&local["markdown"]));
                self.guide.filename = string(&local["filename"]).into();
                self.guide.preview.clear();
                self.guide.search.clear();
                for key in &self.guide.defaults {
                    if !self.guide.private
                        && !list(&local["disabled_skills"]).contains(&json!(key))
                        && !self.guide.selected.contains(key)
                    {
                        self.guide.selected.push(key.clone());
                    }
                }
            }
            if !list(&self.project["proposals"])
                .iter()
                .any(|p| p["proposal_id"] == self.proposal["proposal_id"])
            {
                self.proposal = Value::Null;
            }
            if let Some(e) = self.project["problem"]
                .as_str()
                .filter(|s| !s.is_empty())
                .map(str::to_owned)
            {
                self.fail(format!("Timeline needs repair. Undo the last change. {e}"));
            }
        }
        if data["proposal"].is_object() {
            self.proposal = data["proposal"].take();
            self.status = "Inspect the proposed changes before deciding.".into();
        }
        if data["live"].is_object() {
            if data["preview_revision"] != self.project["revision"] {
                return;
            }
            let plan = data["live"].take();
            if let Some(current) = &mut self.monitor
                && current.reschedule(&plan).unwrap_or(false)
            {
                self.remap = None;
                self.autoplay = false;
                self.status = "Live · updated".into();
                return;
            }
            let (old, new) = self.remap.take().unwrap_or((self.cursor, self.cursor));
            let start = (new + self.cursor - old).clamp(0., self.duration());
            if self.monitor.is_some() || self.player.is_some() {
                self.prepared = Some((live::Live::new(plan, start, false), self.cursor, start));
                self.status = "Updating preview…".into();
            } else {
                self.monitor = Some(live::Live::new(plan, start, self.autoplay));
                self.playing = self.autoplay;
            }
            self.autoplay = false;
        }
        if let Some(path) = data["preview"].as_str() {
            self.monitor = None;
            let player = Player::new(path.to_owned().into());
            if let Some(w) = &self.waker {
                player.set_waker(w.clone())
            }
            if self.cursor >= self.duration() {
                self.cursor = 0.;
            }
            if self.cursor > 0. {
                player.seek(self.cursor);
            }
            player.set_volume(self.volume);
            if self.autoplay || self.playing {
                player.play();
                self.playing = true;
            }
            self.player = Some(player);
            self.autoplay = false;
        }
    }
}
fn setup(s: &mut Editor, waker: Waker) {
    s.minimal = rune::prefs::Prefs::open("org.orcaeditor.Rune")
        .get("minimal")
        .unwrap_or(false);
    let cache = rune::ImageCache::new(waker.clone());
    s.logo = Some(cache.svg(&include_bytes!("../assets/iris.svg")[..], 32., 3.));
    s.frame = Some(cache.svg(&include_bytes!("../assets/iris-frame.svg")[..], 1440., 1.));
    s.images = Some(cache);
    s.waker = Some(waker.clone());
    s.bridge = Some(Bridge::start(waker));
    if let Ok(path) = std::env::var("ORCA_PROJECT")
        && !path.is_empty()
    {
        s.send(json!({"action":"open","path":path}));
    }
}
fn poll(s: &mut Editor, _: f64, tx: &mut Tx) -> bool {
    let mut changed = false;
    while let Some(reply) = s.bridge.as_ref().and_then(|b| b.replies.try_recv().ok()) {
        changed |= reply.as_object().is_some_and(|o| !o.is_empty());
        s.update(reply, tx);
    }
    if let Some(live) = &mut s.monitor
        && live.needs_tick()
    {
        tx.wake_after(Duration::from_millis(8));
        match live.tick(s.volume) {
            Ok(Some(time)) => {
                s.cursor = time;
                s.playing = live.playing;
                changed = true;
            }
            Ok(None) => {}
            Err(e) => {
                s.autoplay = s.playing;
                s.playing = false;
                s.monitor = None;
                s.send(json!({"action":"preview","live":false}));
                s.status = format!("Preparing a rendered preview ({e})");
                changed = true;
            }
        }
    }
    if let Some(p) = &s.player {
        if let PlayerState::Failed(err) = p.state() {
            s.player = None;
            s.playing = false;
            s.fail(format!("Playback failed. Check system media codecs. {err}"));
            changed = true;
        } else if s.playing || p.is_playing() {
            tx.wake_after(Duration::from_millis(33));
            s.cursor = p.time().clamp(0., s.duration());
            if p.state() == PlayerState::Ended {
                s.playing = false;
                s.cursor = s.duration();
            }
            changed = true;
        }
    }
    if let Some((next, old, new)) = &mut s.prepared {
        tx.wake_after(Duration::from_millis(5));
        if s.playing {
            next.follow(*new + s.cursor - *old);
        }
        match next.tick(0.) {
            Ok(Some(at)) => {
                let (mut ready, _, _) = s.prepared.take().unwrap();
                if s.playing {
                    ready.toggle();
                }
                if let Some(player) = s.player.take() {
                    player.pause();
                }
                s.monitor = Some(ready);
                s.cursor = at;
                s.status = "Live · updated".into();
                changed = true;
            }
            Ok(None) => {}
            Err(e) => {
                s.prepared = None;
                s.fail(format!("Monitor update failed. {e}"));
                changed = true;
            }
        }
    }
    if !s.project.is_null() {
        if s.refresh_monitor && s.pending.is_empty() && s.rendering != "preview" {
            s.refresh_monitor = false;
            s.act("preview");
        }
        let interval = Duration::from_millis(if !s.rendering.is_empty() {
            120
        } else if !s.project["agent"]["mode"].is_null() || s.playing {
            35
        } else {
            180
        });
        if s.pending.is_empty() && s.next_poll.is_none_or(|t| Instant::now() >= t) {
            let pending: Vec<_> = list(&s.project["proposals"])
                .iter()
                .map(|p| &p["proposal_id"])
                .collect();
            s.send(
                json!({"action":"poll","pending":pending,"serial":s.project["agent"]["serial"]}),
            );
            s.next_poll = Some(Instant::now() + interval);
        }
        tx.wake_after(interval);
    }
    changed
}

fn dialog(s: &mut Editor, tx: &mut Tx, action: &'static str) {
    let mut options = FileDialogOptions::default();
    if action == "attach_voice" {
        options.title = "Attach voice recording (WAV, up to 60 seconds)".into();
        options
            .filters
            .push(("Voice recording".into(), vec!["wav".into()]));
        tx.open_files(options, |s: &mut Editor, answer, _| match answer {
            Ok(Some(files)) if files.len() == 1 => {
                s.send(json!({"action":"attach_voice","path":files[0]}))
            }
            Ok(Some(_)) => s.fail("Choose one WAV recording"),
            Err(e) => s.fail(e.to_string()),
            _ => (),
        });
    } else if matches!(action, "import" | "link" | "replace") {
        options.title = match action {
            "link" => "Link originals without copying",
            "replace" => "Replace selected clip with this file",
            _ => "Copy media into project",
        }
        .into();
        options.filters.push((
            "Media".into(),
            "mp4 mkv mov webm m4v mp3 wav aac flac m4a jpg jpeg png webp"
                .split_whitespace()
                .map(String::from)
                .collect(),
        ));
        tx.open_files(options, move |s: &mut Editor, answer, _| match answer {
            Ok(Some(files)) if action == "replace" && files.len() == 1 => {
                s.send(json!({"action":action,"path":files[0],"id":s.selected}))
            }
            Ok(Some(_)) if action == "replace" => s.fail("Choose one replacement file"),
            Ok(Some(files)) => s.send(json!({"action":action,"paths":files})),
            Err(e) => s.fail(e.to_string()),
            _ => (),
        });
    } else if action == "open" {
        options.title = "Open Orca project folder".into();
        tx.open_folder(options, |s: &mut Editor, answer, _| match answer {
            Ok(Some(path)) => s.send(json!({"action":"open","path":path})),
            Err(e) => s.fail(e.to_string()),
            _ => (),
        });
    } else {
        if action == "new" {
            options.title = "Name a new project folder".into();
            options.file_name = Some("Untitled edit".into());
        } else {
            options.title = "Export verified video".into();
            options.file_name = Some(format!("{}.mp4", string(&s.project["name"])));
            options
                .filters
                .push(("MP4 video".into(), vec!["mp4".into()]));
        }
        tx.save_file(options,move |s:&mut Editor,answer,_|match answer{
            Ok(Some(path))=>s.send(json!({"action":action,"path":path,"cpu":s.cpu_only,"quality":if s.high_quality{"high"}else{"standard"}})),
            Err(e)=>s.fail(e.to_string()),_=>()
        });
    }
}

fn keyboard(s: &mut Editor, e: &KeyEvent, tx: &mut Tx) -> bool {
    if tx.text_focused() {
        return false;
    }
    match &e.key {
        Key::Escape if s.full => {
            tx.set_full_screen(false);
            s.full = false;
        }
        Key::Escape => {
            s.desk = false;
            s.help = false;
            s.library_menu = false;
        }
        Key::Command('o') => dialog(s, tx, "open"),
        Key::Command('n') => dialog(s, tx, "new"),
        _ if s.project.is_null() => return false,
        Key::Command('i') => dialog(s, tx, "import"),
        Key::Command('z') => s.act(if e.mods.shift { "redo" } else { "undo" }),
        Key::Command('y') => s.act("redo"),
        Key::Text(c) if c == " " => s.toggle(),
        Key::Text(c) if c.eq_ignore_ascii_case("s") && !e.mods.cmd => s.act("split"),
        Key::Left => s.step(-1.),
        Key::Right => s.step(1.),
        Key::Delete if !s.selected.is_empty() => s.act("remove"),
        _ => return false,
    }
    true
}
fn main() {
    if std::env::args().nth(1).as_deref() == Some("--monitor-pipe") {
        capture::serve();
        return;
    }
    // The icon build.rs embeds, for the title bar, taskbar and Alt+Tab.
    #[cfg(windows)]
    rune::set_app_icon_resource(1);
    rune::App::new(AppSpec {
        setup: Some(setup),
        poll: Some(poll),
        min_size: Some((960., 620.)),
        scenes: &[("minimal", |s| s.minimal = true)],
        ..AppSpec::new(
            "Orca Editor",
            (1280., 800.),
            || Editor {
                zoom: 1.,
                volume: 1.,
                ..Default::default()
            },
            ui::view,
        )
    })
    .app_id("org.orcaeditor.Rune")
    .on_key_capture(keyboard)
    .run();
}

#[cfg(test)]
mod tests {
    use super::*;
    use rune::{Env, Runtime};

    fn press(rt: &mut Runtime<Editor>, key: &str) {
        let (x, y) = rt
            .find(key)
            .unwrap_or_else(|| panic!("missing control {key}"));
        rt.pointer_down(x, y);
        rt.pointer_up(x, y);
        rt.frame(1. / 60.);
    }

    #[test]
    fn both_themes_preserve_the_active_edit() {
        for size in [(960., 620.), (1280., 800.)] {
            let mut rt = Runtime::new(
                Editor {
                    project: json!({"name":"Orca", "path":"/example", "revision":3, "duration":2., "fps":24.,
                    "tracks":[{"id":"V1","kind":"video","clips":[{"id":"clip","name":"A","start":0.,"length":2.}]}]}),
                    cursor: 1.,
                    selected: "clip".into(),
                    studio: json!({"revision":3}),
                    zoom: 1.,
                    ..Default::default()
                },
                ui::view,
                size,
                Env {
                    scale: 1.,
                    system_dark: true,
                },
            );
            rt.frame(0.);
            assert!(!rt.state.minimal);
            press(&mut rt, "workspace-graphics");
            assert!(rt.find("add-caption").is_some());
            press(&mut rt, "theme-minimal");
            assert!(rt.state.minimal && rt.state.workspace == Workspace::Graphics);
            press(&mut rt, "workspace-code");
            assert!(rt.find("jsx").is_some());
            press(&mut rt, "theme-aero");
            assert!(!rt.state.minimal && rt.state.workspace == Workspace::Code);
            press(&mut rt, "workspace-edit");
            assert!(rt.state.workspace == Workspace::Edit);
            assert_eq!(rt.state.selected, "clip");
            assert_eq!(rt.state.cursor, 1.);
            assert_eq!(rt.state.project["revision"], 3);
        }
    }
}
