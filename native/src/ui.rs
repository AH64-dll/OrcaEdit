mod aero;
use super::*;
use rune::{
    Color, Cursor, Cx, Drag, El, Icon, Phase, ScrollSpec, SurfaceFit, TextStyle, col, el, icon,
    row, text, text_input, tok::type_,
};

const BG: u32 = 0x0d1016;
const PANEL: u32 = 0x181c25;
const LINE: u32 = 0x303642;
const CONTROL: u32 = 0x252b37;
const INK: u32 = 0xf3f6fb;
const FAINT: u32 = 0xa4afc2;
const MINT: u32 = 0x68e8cf;
const LILAC: u32 = 0xb7acff;
const ALERT: u32 = 0xff9a84;
const STAGE: u32 = 0x090b10;

static ORCA: Icon = Icon {
    name: "orca-mark",
    view: 64.,
    body: r##"<path fill="currentColor" d="M3 38Q8 25 26 22Q32 11 44 8Q38 15 39 23Q48 26 53 26Q55 20 63 19Q61 25 57 28Q60 31 60 37Q54 36 51 31Q44 32 38 38Q31 46 18 46Q3 46 3 38Z"/><path fill="#101620" d="M5 40Q15 43 24 37Q31 32 40 33Q29 46 17 45Q8 45 5 40ZM16 32Q18 26 27 27Q23 33 16 32Z"/><path fill="currentColor" d="M22 41Q27 50 38 51Q31 45 31 38Z"/>"##,
};
static PLAY: Icon = Icon {
    name: "play",
    view: 24.,
    body: r#"<path fill="currentColor" d="M6 3L21 12L6 21Z"/>"#,
};
static PAUSE: Icon = Icon {
    name: "pause",
    view: 24.,
    body: r#"<path fill="currentColor" d="M5 4H10V20H5ZM14 4H19V20H14Z"/>"#,
};
static MEDIA: Icon = Icon {
    name: "media",
    view: 24.,
    body: r#"<path fill="none" stroke="currentColor" stroke-width="1.6" d="M3 4H21V20H3ZM3 9H21M7 4L10 9M14 4L17 9"/><path fill="currentColor" d="M10 11L15 14L10 17Z"/>"#,
};
static FOLDER: Icon = Icon {
    name: "folder",
    view: 24.,
    body: r#"<path fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" d="M2 5H10L13 8H22V20H2ZM2 10H22"/>"#,
};
static PLUS: Icon = Icon {
    name: "plus",
    view: 24.,
    body: r#"<path fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" d="M5 12H19M12 5V19"/>"#,
};
static UP: Icon = Icon {
    name: "export",
    view: 24.,
    body: r#"<path fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" d="M5 13V20H19V13M12 15V3M6 9L12 3L18 9"/>"#,
};
static CUT: Icon = Icon {
    name: "cut",
    view: 24.,
    body: r#"<g fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"><circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M8 8L20 20M8 16L20 4"/></g>"#,
};

fn c(rgb: u32) -> Color {
    Color::srgb(rgb)
}
fn label(msg: impl Into<String>, size: f32, weight: f32, tint: u32) -> El {
    text(msg.into())
        .font(TextStyle::new(size, weight))
        .color(c(tint))
}
fn title(msg: impl Into<String>) -> El {
    label(msg, 13., 600., INK)
}
fn hint(msg: impl Into<String>) -> El {
    label(msg, 12., 400., FAINT).wrap()
}
fn eyebrow(msg: impl Into<String>) -> El {
    text(msg.into())
        .font(type_::SECTION.tracking(1.))
        .color(c(FAINT))
}
fn divider() -> El {
    el().w_full().h(1.).fill(c(LINE))
}
fn space() -> El {
    el().grow(1.)
}
fn panel() -> El {
    col().radius(10.).clip_rounded(10.).fill(c(PANEL))
}
fn btn(
    key: &str,
    name: &str,
    art: Option<&'static Icon>,
    active: bool,
    enabled: bool,
    f: impl Fn(&mut Editor, &mut Tx) + 'static,
) -> El {
    let tint = if !enabled {
        0x788295
    } else if active {
        BG
    } else {
        INK
    };
    let mut b = row()
        .key(key.to_owned())
        .role("button")
        .label(name.to_owned())
        .radius(7.)
        .px(11.)
        .h(32.)
        .gap(6.)
        .center()
        .fill(c(if active && enabled {
            MINT
        } else if enabled {
            CONTROL
        } else {
            0x1e232c
        }));
    if let Some(g) = art {
        b = b.child(icon(g, 16.).color(c(tint)));
    }
    if !name.is_empty() {
        b = b.child(label(name, 12., 600., tint));
    }
    if enabled {
        b = b
            .cursor(Cursor::Pointer)
            .focusable(true)
            .hover_fill(c(if active { 0x9df5df } else { 0x3a4352 }))
            .on_press(f);
    }
    b
}
fn action(key: &'static str, name: &str, enabled: bool) -> El {
    btn(
        key,
        name,
        if key == "split" { Some(&CUT) } else { None },
        false,
        enabled,
        move |s, _| s.act(key),
    )
}
fn picker(key: &'static str, name: &str, art: &'static Icon, primary: bool) -> El {
    btn(key, name, Some(art), primary, true, move |s, tx| {
        dialog(s, tx, key)
    })
}
fn time(t: f64) -> String {
    let ms = (t * 1000.).round() as u64;
    format!("{:02}:{:02}.{:03}", ms / 60000, ms / 1000 % 60, ms % 1000)
}
fn status(s: &Editor) -> El {
    let mut bar = row()
        .h(34.)
        .px(12.)
        .gap(9.)
        .items_center()
        .child(
            el().size(6., 6.)
                .radius(3.)
                .fill(c(if s.error { ALERT } else { MINT })),
        )
        .child(
            label(&s.status, 12., 500., if s.error { ALERT } else { FAINT })
                .key("status")
                .role("status")
                .grow(1.)
                .truncate(),
        );
    if !s.rendering.is_empty() {
        bar = bar.child(action("cancel", "Cancel", true).h(26.));
    } else if !s.output.is_empty() {
        bar = bar.child(
            btn("reveal", "Show export", None, false, true, |s, tx| {
                if let Err(e) = tx.reveal_path(&s.output) {
                    s.fail(e.to_string())
                }
            })
            .h(26.),
        );
    }
    if !s.project.is_null() {
        bar = bar.child(label(
            format!("Revision {}", s.project["revision"]),
            11.,
            500.,
            FAINT,
        ));
    }
    bar
}
fn welcome(s: &Editor) -> El {
    let mut root = col().w_full().h_full().center().fill(c(BG));
    let hero = col()
        .center()
        .gap(6.)
        .child(icon(&ORCA, 108.).color(c(MINT)))
        .child(label("Orca Editor", 38., 600., INK))
        .child(label(
            "Local video editing with agent review",
            15.,
            400.,
            FAINT,
        ));
    let buttons = row()
        .gap(10.)
        .child(picker("new", "New project", &PLUS, true).h(44.).w(162.))
        .child(picker("open", "Open folder", &FOLDER, false).h(44.).w(162.));
    root = root
        .child(hero)
        .child(el().h(32.))
        .child(buttons)
        .child(el().h(24.))
        .child(aero::theme_picker(s))
        .child(el().h(34.));
    if !s.status.is_empty() {
        root = root.child(
            label(&s.status, 13., 500., if s.error { ALERT } else { FAINT })
                .max_w(500.)
                .wrap(),
        );
    }
    root.on_drop_files(|s: &mut Editor, files, _| {
        if let Some(path) = files.first() {
            s.send(json!({"action":"open","path":path}))
        }
    })
}
fn header(s: &Editor) -> El {
    row()
        .h(54.)
        .items_center()
        .gap(8.)
        .px(6.)
        .child(icon(&ORCA, 40.).color(c(MINT)))
        .child(label("Orca", 19., 600., INK))
        .child(el().w(14.))
        .child(picker("new", "New", &PLUS, false))
        .child(picker("open", "Open", &FOLDER, false))
        .child(el().w(10.))
        .child(title(string(&s.project["name"])).grow(1.).truncate())
        .child(aero::theme_picker(s))
        .child(action("refresh", "Refresh", true))
        .child(btn(
            "export-panel",
            "Export",
            Some(&UP),
            true,
            s.duration() > 0.,
            |s, _| s.panel = Panel::Export,
        ))
}
fn linked_controls(a: &Value) -> El {
    let id = a["id"].clone();
    let other = id.clone();
    let online = a["online"] == true;
    col()
        .gap(4.)
        .child(hint(format!(
            "{} · proxy {}",
            if online {
                "Linked"
            } else {
                "Offline or changed"
            },
            string(&a["proxy"])
        )))
        .child(
            row()
                .gap(4.)
                .child(btn(
                    &format!("relink-{}", string(&a["id"])),
                    "Relink",
                    None,
                    false,
                    true,
                    move |_, tx| {
                        let id = id.clone();
                        let options = FileDialogOptions {
                            title: "Locate original media".into(),
                            ..Default::default()
                        };
                        tx.open_files(options, move |s: &mut Editor, answer, _| match answer {
                            Ok(Some(paths)) if paths.len() == 1 => {
                                s.send(json!({"action":"relink","id":id,"path":paths[0]}))
                            }
                            Ok(Some(_)) => s.fail("Choose one original file"),
                            Err(e) => s.fail(e.to_string()),
                            _ => (),
                        });
                    },
                ))
                .child(btn(
                    &format!("collect-{}", string(&a["id"])),
                    "Collect",
                    None,
                    false,
                    online,
                    move |s, _| s.send(json!({"action":"collect","id":other})),
                )),
        )
}
fn media(s: &Editor, w: f32) -> El {
    let assets = list(&s.project["assets"]);
    let mut items = col()
        .key("bin")
        .grow(1.)
        .gap(7.)
        .scroll(ScrollSpec::default());
    for a in assets {
        if a["linked"] == true {
            items = items.child(linked_controls(a));
        }
        let id = a["id"].clone();
        let info = if a["kind"] == "image" {
            "Image   ·   5s still".into()
        } else {
            format!(
                "{}   ·   {}",
                string(&a["kind"]),
                time(number(&a["length"]))
            )
        };
        items = items.child(
            row()
                .key(format!("asset-{}", string(&id)))
                .h(58.)
                .radius(7.)
                .px(9.)
                .gap(9.)
                .items_center()
                .fill(c(CONTROL))
                .child(icon(&MEDIA, 20.).color(c(if a["kind"] == "audio" { MINT } else { LILAC })))
                .child(
                    col()
                        .grow(1.)
                        .gap(4.)
                        .child(title(string(&a["name"])).truncate_middle())
                        .child(label(info, 11., 400., FAINT).truncate()),
                )
                .child(icon(&PLUS, 17.).color(c(INK)))
                .role("button")
                .label(format!("Append {}", string(&a["name"])))
                .focusable(true)
                .cursor(Cursor::Pointer)
                .hover_fill(c(0x343e50))
                .on_press(move |s: &mut Editor| s.send(json!({"action":"append","id":id}))),
        );
    }
    if assets.is_empty() {
        items = items.child(
            col()
                .gap(10.)
                .center()
                .h(155.)
                .child(icon(&MEDIA, 30.).color(c(FAINT)))
                .child(hint("Drop media here")),
        );
    }
    panel()
        .w(w)
        .padding(14.)
        .gap(14.)
        .child(
            row()
                .items_center()
                .child(title("Media"))
                .child(space())
                .child(label(assets.len().to_string(), 12., 500., FAINT)),
        )
        .child(
            row()
                .gap(5.)
                .child(picker("link", "Link", &PLUS, true))
                .child(picker("import", "Copy", &PLUS, false)),
        )
        .child(items)
        .child(hint("Click a file to append it to the timeline."))
}
fn stage(s: &Editor) -> El {
    let mut screen = col()
        .key("monitor")
        .grow(1.)
        .fill(c(STAGE))
        .clip_rounded(8.)
        .center()
        .gap(10.);
    if let Some(live) = &s.monitor {
        screen = screen
            .child(live.view())
            .on_press(|s: &mut Editor| s.toggle());
    } else if let Some(player) = &s.player {
        screen = screen
            .video(player, SurfaceFit::Fit)
            .on_press(|s: &mut Editor| s.toggle());
    } else {
        let msg = if !s.rendering.is_empty() {
            "Rendering…"
        } else if s.duration() > 0. {
            "Play the current timeline"
        } else if list(&s.project["assets"]).is_empty() {
            "Import media to begin"
        } else {
            "Click a file to add it to the timeline"
        };
        screen = screen
            .child(icon(&ORCA, 70.).color(c(0x485565)))
            .child(label(msg, 13., 500., FAINT));
        if s.duration() > 0. && s.rendering.is_empty() {
            screen = screen.child(btn(
                "make-preview",
                "Preview",
                Some(&PLAY),
                true,
                true,
                |s, _| s.act("preview"),
            ));
        }
    }
    let bar = row()
        .h(42.)
        .items_center()
        .gap(6.)
        .child(
            text(time(s.cursor))
                .font(type_::MONO_CAPTION.mono())
                .color(c(MINT)),
        )
        .child(space())
        .child(btn(
            "prev",
            "−1f",
            None,
            false,
            s.duration() > 0.,
            |s, _| s.step(-1.),
        ))
        .child(
            btn(
                "play",
                "",
                Some(if s.playing { &PAUSE } else { &PLAY }),
                true,
                s.duration() > 0.,
                |s, _| s.toggle(),
            )
            .label(if s.playing { "Pause" } else { "Play" })
            .w(44.),
        )
        .child(btn(
            "next",
            "+1f",
            None,
            false,
            s.duration() > 0.,
            |s, _| s.step(1.),
        ))
        .child(space())
        .child(
            text(time(s.duration()))
                .font(type_::MONO_CAPTION.mono())
                .color(c(FAINT)),
        );
    panel()
        .grow(1.)
        .padding(10.)
        .gap(6.)
        .child(drawing(s, screen))
        .child(bar)
}
fn property(name: &str, value: impl Into<String>) -> El {
    row()
        .items_center()
        .gap(5.)
        .child(label(name, 12., 400., FAINT))
        .child(space())
        .child(label(value, 12., 500., INK).truncate())
}
fn inspector(s: &Editor) -> El {
    let content = col().gap(14.);
    let Some(clip) = s.clip() else {
        return content
            .child(eyebrow("SEQUENCE"))
            .child(property("Duration", time(s.duration())))
            .child(property(
                "Frame rate",
                format!("{:.3} fps", number(&s.project["fps"])),
            ))
            .child(property(
                "Tracks",
                list(&s.project["tracks"]).len().to_string(),
            ))
            .child(divider())
            .child(title("Clip inspector"))
            .child(hint(
                "Select a timeline clip to trim, mute or reposition it.",
            ))
            .child(divider())
            .child(eyebrow("SHORTCUTS"))
            .child(property("Play / pause", "Space"))
            .child(property("Step one frame", "←  →"))
            .child(property("Split", "S"))
            .child(property("Undo", "Ctrl Z"));
    };
    let editable = clip["locked"] != true;
    content
        .child(title(string(&clip["name"])).wrap())
        .child(property("Position", time(number(&clip["start"]))))
        .child(property("Source in", time(number(&clip["source"]))))
        .child(property("Duration", time(number(&clip["length"]))))
        .child(property("Effects", clip["effects"].to_string()))
        .child(divider())
        .child(eyebrow(if editable { "AT PLAYHEAD" } else { "LOCKED" }))
        .child(
            row()
                .gap(6.)
                .child(action("trim in", "Trim in", editable).grow(1.))
                .child(action("trim out", "Trim out", editable).grow(1.)),
        )
        .child(action("move", "Move start here", editable))
        .child(action(
            "mute",
            if clip["muted"] == true {
                "Unmute"
            } else {
                "Mute"
            },
            editable,
        ))
        .child(action("ripple", "Ripple delete", editable))
        .child(btn(
            "replace",
            "Replace source…",
            None,
            false,
            editable,
            |s, tx| dialog(s, tx, "replace"),
        ))
}
fn about() -> El {
    let mut info = col()
        .gap(5.)
        .child(eyebrow("ABOUT ORCA EDITOR"))
        .child(hint(env!("ORCA_BUILD")));
    static BUILD: std::sync::OnceLock<Value> = std::sync::OnceLock::new();
    let build = BUILD.get_or_init(|| {
        std::env::current_exe()
            .ok()
            .and_then(|p| std::fs::read(p.parent()?.join("BUILD.json")).ok())
            .and_then(|bytes| serde_json::from_slice(&bytes).ok())
            .unwrap_or_default()
    });
    if build.is_object() {
        info = info.child(hint(format!(
            "{}\nEXE SHA-256 {}\nWheel SHA-256 {}",
            build["features"],
            string(&build["exeSha256"]),
            string(&build["wheelSha256"])
        )));
    }
    info
}

fn drawing(s: &Editor, screen: El) -> El {
    if s.mark.tool.is_empty() || s.panel != Panel::Agent {
        return screen;
    }
    let mut overlay = el()
        .absolute(0., 0.)
        .w_full()
        .h_full()
        .cursor(Cursor::Pointer);
    if s.mark.tool == "rectangle" && s.mark.pixels.len() > 1 {
        let (x, y) = s.mark.pixels[0];
        let (u, v) = s.mark.pixels[1];
        overlay = overlay.child(
            el().absolute(x.min(u), y.min(v))
                .size((x - u).abs(), (y - v).abs())
                .border(2., c(0xffc454)),
        );
    }
    let mut previous: Option<(f32, f32)> = None;
    for &(x, y) in &s.mark.pixels {
        if let Some((u, v)) = previous
            && s.mark.tool == "arrow"
        {
            let length = (x - u).hypot(y - v).max(1.);
            let dx = (x - u) / length;
            let dy = (y - v) / length;
            for side in [-1., 1.] {
                for i in 1..12 {
                    let k = i as f32;
                    overlay = overlay.child(
                        el().absolute(
                            x - k * (dx + 0.65 * side * dy),
                            y - k * (dy - 0.65 * side * dx),
                        )
                        .size(3., 3.)
                        .fill(c(0xffc454)),
                    );
                }
            }
            let count = (length / 2.).clamp(1., 400.) as i32;
            for i in 1..count {
                let f = i as f32 / count as f32;
                overlay = overlay.child(
                    el().absolute(u + (x - u) * f, y * f + v * (1. - f))
                        .size(3., 3.)
                        .fill(c(0xffc454)),
                );
            }
        }
        previous = Some((x, y));
        overlay = overlay.child(
            el().absolute(x - 3., y - 3.)
                .size(6., 6.)
                .radius(3.)
                .fill(c(0xffc454)),
        );
    }
    screen.child(overlay.on_drag(|s: &mut Editor, d: &mut Drag, _| {
        if d.phase == Phase::Down {
            s.mark.points.clear();
            s.mark.pixels.clear();
            s.mark.start = Some(s.cursor);
        }
        let w = number(&s.project["canvas"][0]).max(1.) as f32;
        let h = number(&s.project["canvas"][1]).max(1.) as f32;
        let scale = (d.w / w).min(d.h / h).max(0.0001);
        let x = (d.x - (d.w - w * scale) / 2.) / (w * scale);
        let y = (d.y - (d.h - h * scale) / 2.) / (h * scale);
        if !(0.0..=1.0).contains(&x) || !(0.0..=1.0).contains(&y) {
            return;
        }
        let mark = &mut s.mark;
        if mark.pixels.len() >= 1024 {
            return;
        }
        if mark.tool == "pin"
            || (matches!(mark.tool.as_str(), "rectangle" | "arrow") && mark.points.len() == 2)
        {
            mark.points.pop();
            mark.pixels.pop();
        }
        let at = if mark.tool == "motion" {
            s.cursor
        } else {
            mark.start.unwrap_or(s.cursor)
        };
        if mark.tool == "motion" && mark.points.last().is_some_and(|p| p[2] >= at) {
            mark.points.pop();
            mark.pixels.pop();
        }
        mark.points.push([x as f64, y as f64, at]);
        mark.pixels.push((d.x, d.y));
    }))
}

fn comments(s: &Editor) -> El {
    let mark = &s.mark;
    let mut body = col()
        .gap(7.)
        .child(eyebrow("FRAME COMMENTS"))
        .child(hint(format!(
            "{}  →  {}  ·  {} points",
            time(mark.start.unwrap_or(s.cursor)),
            time(s.cursor),
            mark.points.len()
        )))
        .child(
            text_input(&s.note, type_::BODY.lh(18.))
                .key("instruction")
                .label("Comment or transcript")
                .h(72.)
                .padding(9.)
                .return_inserts_newline(true)
                .radius(5.)
                .fill(c(BG))
                .color(c(INK))
                .on_edit(|s: &mut Editor| &mut s.note),
        )
        .child(
            row()
                .gap(5.)
                .child(btn(
                    "start-range",
                    "Start here",
                    None,
                    mark.start.is_some(),
                    true,
                    |s, _| s.mark.start = Some(s.cursor),
                ))
                .child(btn(
                    "clear-drawing",
                    "Clear marks",
                    None,
                    false,
                    true,
                    |s, _| {
                        s.mark.start = None;
                        s.mark.points.clear();
                        s.mark.pixels.clear();
                        s.mark.tool.clear();
                    },
                )),
        );
    for tools in [
        [("pin", "Pin"), ("rectangle", "Box"), ("arrow", "Arrow")],
        [("freehand", "Draw"), ("motion", "Trace"), ("", "Off")],
    ] {
        let mut bar = row().gap(4.);
        for (tool, label) in tools {
            bar = bar.child(btn(
                &format!("mark-{label}"),
                label,
                None,
                s.mark.tool == tool,
                true,
                move |s, _| {
                    s.mark.tool = tool.into();
                    s.mark.points.clear();
                    s.mark.pixels.clear();
                    s.mark.start = None;
                },
            ));
        }
        body = body.child(bar);
    }
    if !mark.tool.is_empty() {
        body=body.child(hint("Drag on the monitor. For a timed path, play the clip and trace the subject. Marks stay out of exports."))
            .child(btn("propose-motion","Suggest animation",None,mark.animate,true,|s,_| s.mark.animate = !s.mark.animate));
    }
    for value in list(&s.project["objects"]) {
        let id = string(value).to_owned();
        body = body.child(btn(
            &format!("target-{id}"),
            &format!("Follow {}", string(value)),
            None,
            mark.object == id,
            true,
            move |s, _| {
                if s.mark.object == id {
                    s.mark.object.clear();
                } else {
                    s.mark.object = id.clone();
                }
            },
        ));
    }
    body = body.child(
        row()
            .gap(4.)
            .child(if mark.recording {
                action("stop_voice", "Stop recording", true)
            } else {
                action("record_voice", "Record", true)
            })
            .child(btn(
                "attach_voice",
                "Attach WAV",
                None,
                false,
                !mark.recording,
                |s, tx| dialog(s, tx, "attach_voice"),
            )),
    );
    if mark.voice {
        body = body
            .child(
                row()
                    .gap(3.)
                    .child(btn("preview-voice", "Listen", None, false, true, |s, _| {
                        s.send(json!({"action":"play_voice"}))
                    }))
                    .child(action("dictate", "Dictate", true))
                    .child(action("discard_voice", "Clear", true)),
            )
            .child(btn(
                "voice-chat",
                "Use transcript in chat",
                None,
                false,
                !s.note.text.is_empty(),
                |s, _| s.chat = TextEdit::new(&s.note.text),
            ));
    }
    body=body.child(btn("save-note","Save frame comment",None,true,!mark.recording,|s,_|{
        let m=&s.mark;
        let begin=m.start.unwrap_or(s.cursor);
        s.send(json!({"action":"note","text":s.note.text,"id":s.selected,"time":begin,"end":s.cursor.max(begin),
            "points":m.points,"tool":m.tool,"object_id":m.object,"propose_animation":m.animate}));
    }));
    for note in list(&s.project["notes"]).iter().rev() {
        let id = string(&note["note_id"]).to_owned();
        let at = number(&note["anchor"]["t_start"]);
        let saved = number(&note["original_anchor"]["t_start"]);
        let open = note["status"] == "pending";
        body = body
            .child(divider())
            .child(hint(format!(
                "{}  ·  {}  ·  originally {}",
                string(&note["status"]),
                time(at),
                time(saved)
            )))
            .child(title(string(&note["text"])).wrap());
        if note["needs_review"] == true {
            body = body.child(hint("Anchor needs review after an edit."));
        }
        if !note["request_id"].is_null() {
            body = body.child(hint(format!("Request {}", string(&note["request_id"]))));
        }
        for reply in list(&note["replies"]) {
            body = body.child(hint(format!(
                "{}  {}",
                string(&reply["author"]),
                string(&reply["text"])
            )));
        }
        let mut actions = row().gap(3.).child(btn(
            &format!("jump-{id}"),
            "Go",
            None,
            false,
            true,
            move |s, _| s.seek(at, false),
        ));
        for (action, name) in [
            ("reply_note", "Reply"),
            if open {
                ("resolve", "Resolve")
            } else {
                ("reopen", "Reopen")
            },
        ] {
            let key = id.clone();
            actions = actions.child(btn(
                &format!("{action}-{id}"),
                name,
                None,
                false,
                true,
                move |s, _| s.send(json!({"action":action,"id":key,"text":s.note.text})),
            ));
        }
        body = body.child(actions);
        if note["has_voice"] == true && open {
            let key = id.clone();
            body = body.child(btn(
                &format!("listen-{id}"),
                "Listen to recording",
                None,
                false,
                true,
                move |s, _| s.send(json!({"action":"play_voice","id":key})),
            ));
        }
        let key = id.clone();
        body = body.child(
            row()
                .gap(4.)
                .child(btn(
                    &format!("text-{id}"),
                    "Update text",
                    None,
                    false,
                    !s.note.text.is_empty(),
                    move |s, _| s.send(json!({"action":"transcript","id":key,"text":s.note.text})),
                ))
                .child(btn(
                    &format!("delete-{id}"),
                    if mark.delete_id == id {
                        "Confirm"
                    } else {
                        "Delete"
                    },
                    None,
                    false,
                    true,
                    move |s, _| {
                        if s.mark.delete_id == id {
                            s.send(json!({"action":"delete_note","id":id}));
                            s.mark.delete_id.clear();
                        } else {
                            s.mark.delete_id = id.clone();
                        }
                    },
                )),
        );
    }
    body
}

fn agent(s: &Editor) -> El {
    let mut body = col().gap(10.);
    if !s.proposal.is_null() {
        let id = s.proposal["proposal_id"].clone();
        let stale = s.proposal["base_revision"] != s.project["revision"];
        let changes = serde_json::to_string_pretty(
            &json!({"changes":s.proposal["changes"],"ops":s.proposal["ops"]}),
        )
        .unwrap();
        let other = id.clone();
        return body
            .child(btn("back", "All proposals", None, false, true, |s, _| {
                s.proposal = Value::Null
            }))
            .child(title(string(&s.proposal["label"])).wrap())
            .child(hint(if stale {
                "Stale revision. Ask for a new proposal."
            } else {
                "Review every operation before applying."
            }))
            .child(
                text(changes)
                    .font(TextStyle::new(11., 400.).mono().lh(16.))
                    .wrap()
                    .color(c(INK)),
            )
            .child(
                row()
                    .gap(6.)
                    .child(
                        btn("reject", "Reject", None, false, true, move |s, _| {
                            s.send(json!({"action":"reject","id":id}))
                        })
                        .grow(1.),
                    )
                    .child(
                        btn("approve", "Approve", None, true, !stale, move |s, _| {
                            s.send(json!({"action":"approve","id":other}))
                        })
                        .grow(1.),
                    ),
            );
    }
    let agent = &s.project["agent"];
    let connected = !agent["mode"].is_null();
    body = body
        .child(title(string(&s.project["name"])))
        .child(hint(if connected {
            format!(
                "{} · {} · {}",
                string(&agent["host"]),
                string(&agent["mode"]),
                if agent["seen"].is_null() {
                    "waiting for host"
                } else {
                    "context delivered"
                }
            )
        } else {
            "Disconnected".into()
        }));
    if connected {
        body = body
            .child(
                row()
                    .gap(4.)
                    .child(action("stop", "Stop", true))
                    .child(action("disconnect", "Disconnect", true)),
            )
            .child(hint(if agent["media"] == true {
                "Media permission on"
            } else {
                "Media permission off"
            }))
            .child(hint(format!(
                "Context {} · {}",
                string(&s.project["context_version"]),
                if agent["acknowledged"] == s.project["context_version"] {
                    "read"
                } else {
                    "awaiting read"
                }
            )));
        if agent["task"].is_object() {
            body = body.child(hint(format!(
                "Current request  {}",
                string(&agent["task"]["text"])
            )));
        }
    }
    for m in list(&agent["messages"]).iter().rev().take(6).rev() {
        body = body.child(hint(format!(
            "{}   {}",
            if m["role"] == "user" { "You" } else { "Agent" },
            string(&m["text"])
        )));
    }
    let chat = agent["host"] == "codex-chat";
    if connected && (chat || agent["mode"] != "read") {
        body = body.child(eyebrow("ASK THE AGENT"))
            .child(text_input(&s.chat,type_::BODY.lh(18.)).key("agent-chat").label("Request").return_inserts_newline(true)
                .h(77.).padding(8.).radius(5.).fill(c(BG)).color(c(INK)).on_edit(|s:&mut Editor|&mut s.chat))
            .child(btn("message",if chat {"Send to Codex"} else {"Queue with selection"},None,true,!s.chat.text.trim().is_empty(),|s,_|
                s.send(json!({"action":"message","text":s.chat.text,"time":s.cursor,"id":s.selected}))))
             .child(hint(if chat {"Send shares your request, selection and project context with Codex. Media follows your connection setting."}
                else {"External agents read this request on their next agent_context call."}));
    }
    body = body.child(comments(s)).child(eyebrow("REVIEW INBOX"));
    let inbox = list(&s.project["proposals"]);
    if inbox.is_empty() {
        body = body.child(hint("No proposals waiting."));
    }
    for p in inbox {
        let id = p["proposal_id"].clone();
        body = body.child(
            btn(
                &format!("review-{}", string(&id)),
                if p["stale"] == true {
                    "Stale proposal"
                } else {
                    "Review proposal"
                },
                None,
                false,
                true,
                move |s, _| s.send(json!({"action":"detail","id":id})),
            )
            .child(title(string(&p["label"])).truncate()),
        );
    }
    body = body
        .child(action("focus", "Share playhead & selection", true))
        .child(divider())
        .child(eyebrow("CONNECT AN AGENT"))
        .child(hint(
            "Choose permissions. Copying a new configuration revokes the previous one.",
        ));
    for (key, name) in [
        ("review", "Review proposals"),
        ("live", "Live edit"),
        ("read", "Read only"),
    ] {
        body = body.child(btn(
            key,
            name,
            None,
            s.agent_mode == key,
            true,
            move |s, _| s.agent_mode = key.into(),
        ));
    }
    body = body.child(btn("media-permission", if s.share_media {"✓ Share media with host"}else{"Share media with host"},None,s.share_media,true,|s,_| s.share_media = !s.share_media))
        .child(hint("A connected host may forward media to a remote model. Leave off to share only project data."));
    for (key, name) in [
        ("codex-chat", "Connect Codex CLI"),
        ("files", "Watch folder · copy path"),
        ("codex", "Copy Codex TOML"),
        ("mcp", "Copy MCP JSON"),
        ("opencode", "Copy OpenCode JSON"),
    ] {
        body = body.child(btn(key, name, None, false, true, move |s, _| {
            s.send(
                json!({"action":"connect","format":key,"mode":s.agent_mode,"media":s.share_media}),
            )
        }));
    }
    body = body.child(eyebrow("RECENT AGENT EDITS"));
    if s.inverse.is_object() {
        let id = s.inverse["request_id"].clone();
        body = body
            .child(hint(if s.inverse["can_revert"] == true {
                format!(
                    "Undo {} · {} later actions checked",
                    string(&id),
                    list(&s.inverse["dependencies"]).len()
                )
            } else {
                format!("Conflicts  {}", s.inverse["conflicts"])
            }))
            .child(btn(
                "revert",
                "Apply undo",
                None,
                true,
                s.inverse["can_revert"] == true,
                move |s, _| s.send(json!({"action":"revert","id":id})),
            ))
            .child(btn(
                "clear-inverse",
                "Keep edit",
                None,
                false,
                true,
                |s, _| s.inverse = Value::Null,
            ));
    }
    for a in list(&s.project["history"])
        .iter()
        .filter(|a| a["author"] == "ai" && a["state"] == "applied" && a["reverted_by"].is_null())
        .take(12)
    {
        let id = a["request_id"].clone();
        body = body.child(hint(string(&a["label"]))).child(btn(
            &format!("undo-{}", string(&a["action_id"])),
            "Review undo",
            None,
            false,
            true,
            move |s, _| s.send(json!({"action":"check_revert","id":id})),
        ));
    }
    body.child(about())
}

fn flip_key(keys: &mut Vec<String>, id: &str) {
    if keys.iter().any(|k| k == id) {
        keys.retain(|k| k != id)
    } else {
        keys.push(id.into())
    }
}
fn guidance(s: &Editor) -> El {
    let g = &s.guide;
    let mut body = col().gap(8.).child(eyebrow("SKILLS & MEMORY"))
        .child(hint("Project rules override global defaults. Select each skill here or make it a default for new projects."))
        .child(text_input(&g.search,type_::BODY).key("skill-filter").label("Search skills").h(33.).padding(7.).fill(c(BG)).color(c(INK))
               .on_edit(|s:&mut Editor|&mut s.guide.search))
        .child(btn("exclude-global","Exclude global defaults",None,g.private,true,|s,_|{
            s.guide.private = !s.guide.private;
        }));
    for choice in list(&g.choices) {
        let key = string(&choice["id"]).to_string();
        if !format!("{} {}", key, string(&choice["label"]))
            .to_lowercase()
            .contains(&g.search.text.to_lowercase())
        {
            continue;
        }
        let active = g.selected.contains(&key)
            || (!g.private && g.defaults.contains(&key) && !g.disabled.contains(&key));
        let local = key.clone();
        let global = key.clone();
        let preview = key.clone();
        body = body
            .child(title(&key))
            .child(hint(format!(
                "{} · bundled · ~{} tokens",
                string(&choice["label"]),
                choice["estimate"]
            )))
            .child(
                row()
                    .gap(3.)
                    .child(btn(
                        &format!("here-{key}"),
                        if active { "✓ Here" } else { "Here" },
                        None,
                        active,
                        true,
                        move |s, _| {
                            let g = &mut s.guide;
                            g.selected.retain(|k| k != &local);
                            g.disabled.retain(|k| k != &local);
                            if active {
                                if g.defaults.contains(&local) {
                                    g.disabled.push(local.clone());
                                }
                            } else {
                                g.selected.push(local.clone());
                            }
                        },
                    ))
                    .child(btn(
                        &format!("all-{key}"),
                        if g.defaults.contains(&key) {
                            "✓ All"
                        } else {
                            "All"
                        },
                        None,
                        g.defaults.contains(&key),
                        true,
                        move |s, _| flip_key(&mut s.guide.defaults, &global),
                    ))
                    .child(btn(
                        &format!("see-{key}"),
                        "Read",
                        None,
                        false,
                        true,
                        move |s, _| flip_preview(s, &preview),
                    )),
            );
        if key == g.preview {
            body = body.child(hint(string(&choice["text"])));
        }
    }
    body.child(eyebrow("THIS PROJECT"))
        .child(text_input(&s.memory,type_::BODY.lh(19.)).key("memory").label("Project guidance").return_inserts_newline(true)
            .h(90.).padding(9.).radius(6.).fill(c(BG)).color(c(INK)).on_edit(|s:&mut Editor|&mut s.memory))
        .child(hint("Optional local Markdown · review before saving. Clear the field to remove it."))
        .child(text_input(&g.custom,type_::BODY.lh(18.)).key("custom-skill").label("Paste Markdown").return_inserts_newline(true)
            .h(68.).padding(8.).fill(c(BG)).color(c(INK)).on_edit(|s:&mut Editor|&mut s.guide.custom))
        .child(btn("save-guide","Save project",None,true,true,|s,_|{
            s.send(json!({"action":"guidance","memory":s.memory.text,"skills":s.guide.selected,
                "disabled_skills":s.guide.disabled,"private":s.guide.private,"clear_custom":true,"markdown":s.guide.custom.text,
                "filename":if s.guide.filename.is_empty() {"local.md"} else {&s.guide.filename},"guidance_revision":s.guide_rev}))
        }))
        .child(eyebrow("GLOBAL DEFAULTS"))
        .child(text_input(&g.global,type_::BODY.lh(19.)).key("global-memory").label("Permanent instructions").return_inserts_newline(true)
            .h(90.).padding(9.).radius(6.).fill(c(BG)).color(c(INK)).on_edit(|s:&mut Editor|&mut s.guide.global))
        .child(hint("Kept on this device. Save a blank field to clear it. Keep credentials out."))
        .child(btn("save-global","Save global defaults",None,true,true,|s,_|s.send(json!({"action":"defaults","memory":s.guide.global.text,
            "skills":s.guide.defaults,"defaults_revision":s.project["defaults"]["revision"]}))))
}
fn flip_preview(s: &mut Editor, key: &str) {
    if s.guide.preview == key {
        s.guide.preview.clear();
    } else {
        s.guide.preview = key.into();
    }
}
fn export(s: &Editor) -> El {
    col().gap(14.).child(title("Export video")).child(property("Container","MP4"))
        .child(property("Video","H.264")).child(property("Audio","AAC  ·  48 kHz"))
        .child(btn("encoder",if s.cpu_only {"Encoder  ·  CPU"} else {"Encoder  ·  Auto (GPU first)"},None,true,true,|s,_| s.cpu_only = !s.cpu_only))
        .child(property("Duration",time(s.duration())))
        .child(eyebrow("QUALITY"))
        .child(row().gap(6.).child(btn("standard","Standard",None,!s.high_quality,true,|s,_|s.high_quality=false).grow(1.))
            .child(btn("high","High",None,s.high_quality,true,|s,_|s.high_quality=true).grow(1.)))
        .child(hint("Uses project dimensions and frame rate. Orca checks the finished file and keeps earlier exports."))
        .child(picker("export","Choose destination",&UP,true))
}
fn sidebar(s: &Editor, w: f32) -> El {
    let n = list(&s.project["proposals"]).len();
    let tabs = row()
        .gap(4.)
        .child(
            btn(
                "inspector",
                "Clip",
                None,
                s.panel == Panel::Clip,
                true,
                |s, _| s.panel = Panel::Clip,
            )
            .grow(1.),
        )
        .child(
            btn(
                "agent",
                &if n == 0 {
                    "Agent".into()
                } else {
                    format!("Agent {n}")
                },
                None,
                s.panel == Panel::Agent,
                true,
                |s, _| s.panel = Panel::Agent,
            )
            .grow(1.),
        )
        .child(
            btn(
                "guide",
                "Guide",
                None,
                s.panel == Panel::Guide,
                true,
                |s, _| s.panel = Panel::Guide,
            )
            .grow(1.),
        );
    panel()
        .w(w)
        .padding(12.)
        .gap(12.)
        .child(tabs)
        .child(divider())
        .child(
            col()
                .key(format!(
                    "sidebar-{}",
                    match s.panel {
                        Panel::Agent if !s.proposal.is_null() => 4,
                        _ => s.panel as u8,
                    }
                ))
                .grow(1.)
                .scroll(ScrollSpec::default())
                .child(match s.panel {
                    Panel::Clip => inspector(s),
                    Panel::Agent => agent(s),
                    Panel::Guide => guidance(s),
                    Panel::Export => export(s),
                }),
        )
}

fn scrub(mut area: El, width: f32, start: f64, span: f64, id: Option<String>) -> El {
    if span <= 0. {
        return area;
    }
    area = area
        .cursor(Cursor::Pointer)
        .on_drag(move |s: &mut Editor, d: &mut Drag, tx| {
            if d.phase == Phase::Down {
                d.data = s.cursor as f32;
                if let Some(id) = &id {
                    s.selected = id.clone();
                    s.panel = Panel::Clip;
                }
            }
            let fps = number(&s.project["fps"]).max(1.);
            let t = start + f64::from((d.x / width).clamp(0., 1.)) * span;
            let t = if d.cancelled() {
                d.data.into()
            } else {
                (t * fps).round() / fps
            };
            s.seek(t, d.phase != Phase::Up);
            tx.instant();
        });
    area
}
fn timeline(s: &Editor, width: f32, height: f32) -> El {
    let editable = s.clip().is_some_and(|c| c["locked"] != true);
    let tools = row()
        .h(44.)
        .gap(7.)
        .items_center()
        .child(title("Timeline"))
        .child(el().w(10.))
        .child(action("undo", "Undo", s.project["undo"] == true))
        .child(action("redo", "Redo", s.project["redo"] == true))
        .child(el().w(1.).h(19.).fill(c(LINE)))
        .child(action("split", "Split", editable))
        .child(action("remove", "Remove", editable))
        .child(space())
        .child(label("Drag the ruler to seek", 11., 500., FAINT));
    let rail = 64.;
    let w = width - rail - 30.;
    let dur = s.duration();
    let range = if dur > 0. { dur } else { 30. };
    let x = |t: f64| w * (t / range) as f32;
    let mut ruler = el().key("ruler").size(w, 30.);
    let divisions = (w / 120.).max(2.) as usize;
    for i in 0..divisions * 5 {
        let f = i as f32 / (divisions * 5) as f32;
        let major = i % 5 == 0;
        let h = if major { 9. } else { 4. };
        ruler = ruler.child(el().size(1., h).absolute(w * f, 30. - h).fill(c(if major {
            FAINT
        } else {
            LINE
        })));
        if major {
            ruler = ruler.child(
                label(time(f64::from(f) * range), 10., 500., FAINT).absolute(w * f + 3., 5.),
            );
        }
    }
    let ruler = row().child(el().w(rail)).child(
        scrub(ruler, w, 0., dur, None).child(
            el().size(9., 9.)
                .radius(3.)
                .absolute(x(s.cursor) - 4., 19.)
                .fill(c(MINT)),
        ),
    );
    let mut lanes = col()
        .key("tracks")
        .grow(1.)
        .gap(4.)
        .scroll(ScrollSpec::default());
    let tracks = list(&s.project["tracks"]);
    let mut rows: Vec<_> = tracks.iter().collect();
    let empty_v = json!({"id":"V1","kind":"video"});
    let empty_a = json!({"id":"A1","kind":"audio"});
    if !rows.iter().any(|t| t["kind"] == "video") {
        rows.insert(0, &empty_v);
    }
    if !rows.iter().any(|t| t["kind"] == "audio") {
        rows.push(&empty_a);
    }
    for track in rows {
        let audio = track["kind"] == "audio";
        let mut lane = el().size(w, 46.).fill(c(0x11151d)).radius(5.);
        for clip in list(&track["clips"]) {
            let id = string(&clip["id"]);
            let start = number(&clip["start"]);
            let span = number(&clip["length"]);
            let size = (x(span) - 2.).max(2.);
            let selected = s.selected == id;
            let mut block = row()
                .key(format!("clip-{id}"))
                .size(size, 44.)
                .absolute(x(start), 1.)
                .radius(5.)
                .clip_rounded(5.)
                .items_center()
                .gap(6.)
                .fill(c(if clip["muted"] == true || clip["hidden"] == true {
                    LINE
                } else if audio {
                    0x20564f
                } else {
                    0x484780
                }))
                .border(
                    if selected { 2. } else { 1. },
                    c(if selected {
                        MINT
                    } else if audio {
                        0x34796c
                    } else {
                        0x6361aa
                    }),
                )
                .label(string(&clip["name"]).to_owned());
            if size > 32. {
                block = block
                    .px(10.)
                    .child(title(string(&clip["name"])).grow(1.).truncate());
            }
            if size > 170. {
                block = block.child(label(
                    time(span),
                    11.,
                    500.,
                    if audio { MINT } else { 0xd7d5ff },
                ));
            }
            lane = lane.child(scrub(block, size, start, span, Some(id.into())));
        }
        lane = lane.child(el().size(1.5, 46.).absolute(x(s.cursor), 0.).fill(c(MINT)));
        lanes = lanes.child(
            row()
                .items_center()
                .child(
                    label(
                        string(&track["id"]),
                        12.,
                        600.,
                        if audio { MINT } else { LILAC },
                    )
                    .w(rail - 6.)
                    .truncate(),
                )
                .child(el().w(6.))
                .child(lane),
        );
    }
    panel()
        .h(height)
        .px(14.)
        .gap(4.)
        .child(tools)
        .child(divider())
        .child(ruler)
        .child(lanes)
        .child(el().h(6.))
}
pub(super) fn view(s: &Editor, cx: &mut Cx<Editor>) -> El {
    if !s.minimal || s.full {
        return aero::view(s, cx);
    }
    if s.project.is_null() {
        return welcome(s);
    }
    let (width, height) = cx.window_size();
    let left = (width * 0.2).clamp(195., 325.);
    let right = (width * 0.225).clamp(250., 360.);
    let bottom = (height * 0.28).clamp(200., 330.);
    let center = if s.workspace == Workspace::Edit {
        stage(s)
    } else {
        aero::studio(s)
    };
    let workspace = row()
        .gap(8.)
        .grow(1.)
        .child(media(s, left))
        .child(center)
        .child(sidebar(s, right));
    col()
        .w_full()
        .h_full()
        .px(10.)
        .fill(c(BG))
        .child(header(s))
        .child(aero::minimal_tabs(s))
        .child(workspace)
        .child(el().h(8.))
        .child(timeline(s, width - 20., bottom))
        .child(status(s))
        .on_drop_files(|s: &mut Editor, files, _| s.send(json!({"action":"import","paths":files})))
}
