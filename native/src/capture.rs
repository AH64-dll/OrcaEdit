//! Private offscreen monitor. The host supplies only its own validated render
//! plans. Reuse the exact same surface, color shader and caption textures as Rune.
use crate::{list, live::Live, number, string};
use rune::{
    Cx, El, Env, Runtime,
    render::{Gpu, OFFSCREEN_FORMAT, Offscreen, Renderer},
};
use serde_json::{Value, json};
use std::{
    io::{BufRead, Write},
    time::{Duration, Instant},
};

fn canvas(live: &Live, _: &mut Cx<Live>) -> El {
    rune::col().w_full().h_full().child(live.view())
}

struct Monitor {
    gpu: Gpu,
    renderer: Renderer,
    last: Option<(Runtime<Live>, Offscreen, u64)>,
}

impl Monitor {
    fn capture(&mut self, req: &Value) -> Result<(), String> {
        let plan = &req["plan"];
        let (w, h) = (
            number(&plan["width"]) as u32,
            number(&plan["height"]) as u32,
        );
        let fps = number(&plan["num"]) / number(&plan["den"]);
        let frames = list(&req["frames"]);
        if w == 0
            || h == 0
            || w.max(h) > 3840
            || frames.is_empty()
            || frames.len() > 180
            || !fps.is_finite()
            || fps <= 0.
        {
            return Err("Invalid capture dimensions or time range".into());
        }
        let mut output = std::io::BufWriter::new(
            std::fs::File::create_new(string(&req["output"])).map_err(|e| e.to_string())?,
        );
        for at in frames {
            let index = at.as_u64().ok_or("Invalid frame")?;
            if index >= number(&plan["frames"]) as u64 {
                return Err("Frame outside timeline".into());
            }
            let reuse = if let Some((rt, _, old)) = &mut self.last {
                index >= *old && index - *old <= 120 && rt.state.reschedule(plan)?
            } else {
                false
            };
            if !reuse {
                let live = Live::new(plan.clone(), index as f64 / fps, false);
                let rt = Runtime::new(
                    live,
                    canvas,
                    (w as f32, h as f32),
                    Env {
                        scale: 1.,
                        system_dark: true,
                    },
                );
                self.last = Some((rt, Offscreen::new(&self.gpu.device, w, h), index));
            }
            let (rt, target, old) = self.last.as_mut().unwrap();
            rt.state.follow(index as f64 / fps);
            let started = Instant::now();
            while rt.state.needs_tick() {
                if started.elapsed() > Duration::from_secs(5) {
                    return Err("Monitor frame timed out".into());
                }
                if rt.state.tick(0.)?.is_none() {
                    std::thread::sleep(Duration::from_millis(1));
                }
            }
            *old = index;
            rt.invalidate();
            rt.frame(1. / fps);
            self.renderer.render_runtime_to_offscreen(
                &self.gpu.device,
                &self.gpu.queue,
                target,
                rt,
            );
            output
                .write_all(&target.read(&self.gpu.device))
                .map_err(|e| e.to_string())?;
        }
        output.flush().map_err(|e| e.to_string())
    }
}

pub fn serve() {
    let Ok(gpu) = Gpu::try_new(rune::gpu::Instance::default(), None) else {
        return;
    };
    let mut renderer = Renderer::new(&gpu.device, OFFSCREEN_FORMAT);
    renderer.set_sync_element_shaders(true);
    let mut monitor = Monitor {
        gpu,
        renderer,
        last: None,
    };
    for line in std::io::stdin().lock().lines().map_while(Result::ok) {
        let request = serde_json::from_str(&line).unwrap_or_default();
        let result = match monitor.capture(&request) {
            Ok(()) => json!({"ok":true}),
            Err(e) => {
                monitor.last = None;
                json!({"error":e})
            }
        };
        println!("{result}");
        if std::io::stdout().flush().is_err() {
            break;
        }
    }
}
