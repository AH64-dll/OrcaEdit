//! Real-time GPU WGSL color grading and caption compositing for Orca Editor's live monitor.
//!
//! Runs directly on Rune's GPU backend (DX12 on Windows, Vulkan on Linux, Metal on macOS)
//! over isolated `NativeSurface` video frames. Color math matches MLT's Rec.709 YUV
//! `brightness` and FFmpeg's `eq` / `colorbalance` filters, and composites active caption
//! textures AFTER grading so captions stay crisp and ungraded at up to 1080p60.

use crate::{list, number, string};
use rune::{El, ElementShader, Live as LiveVal, Pixels, ShaderSpec, ShaderUniforms, SurfaceFit};
use serde_json::Value;
use std::collections::HashMap;
use std::sync::OnceLock;

/// Maximum simultaneous caption masks composited in a single WGSL shader pass.
pub const MAX_GPU_CAPTIONS: usize = 4;

/// Single-pass WGSL fragment shader for Rec.709 color grading + post-grade caption compositing.
const MONITOR_WGSL: &str = r#"
fn orca_apply_grade(in_rgb: vec3<f32>, p0: vec4<f32>, p1: vec4<f32>, p2: vec4<f32>, p3: vec4<f32>) -> vec3<f32> {
    var rgb = clamp(in_rgb, vec3<f32>(0.0), vec3<f32>(1.0));
    let brightness = p0.x;
    let contrast = p0.y;
    let gamma = p0.z;
    let saturation = p0.w;

    // 1. MLT-exact Rec.709 TV-range YUV brightness scaling (filter_brightness.c).
    if (abs(brightness - 1.0) > 0.00001) {
        let y = 16.0 + 219.0 * (0.2126 * rgb.r + 0.7152 * rgb.g + 0.0722 * rgb.b);
        let cb = 128.0 + 224.0 * (-0.1145721 * rgb.r - 0.3854279 * rgb.g + 0.5 * rgb.b);
        let cr = 128.0 + 224.0 * (0.5 * rgb.r - 0.4541529 * rgb.g - 0.0458471 * rgb.b);

        let y2 = clamp(y * brightness, 16.0, 235.0);
        let cb2 = clamp((cb - 128.0) * brightness + 128.0, 16.0, 240.0);
        let cr2 = clamp((cr - 128.0) * brightness + 128.0, 16.0, 240.0);

        let yn = (y2 - 16.0) / 219.0;
        let cbn = (cb2 - 128.0) / 224.0;
        let crn = (cr2 - 128.0) / 224.0;

        rgb = clamp(
            vec3<f32>(
                yn + 1.5748 * crn,
                yn - 0.1873243 * cbn - 0.4681243 * crn,
                yn + 1.8556 * cbn,
            ),
            vec3<f32>(0.0),
            vec3<f32>(1.0),
        );
    }

    // 2. FFmpeg eq=contrast.
    if (abs(contrast - 1.0) > 0.00001) {
        rgb = clamp((rgb - vec3<f32>(0.5)) * contrast + vec3<f32>(0.5), vec3<f32>(0.0), vec3<f32>(1.0));
    }

    // 3. FFmpeg eq=gamma.
    if (abs(gamma - 1.0) > 0.00001) {
        let inv_g = 1.0 / max(gamma, 0.01);
        rgb = pow(max(rgb, vec3<f32>(0.0)), vec3<f32>(inv_g));
    }

    // 4. FFmpeg eq=saturation (Rec.709 luma).
    if (abs(saturation - 1.0) > 0.00001) {
        let luma = dot(rgb, vec3<f32>(0.2126, 0.7152, 0.0722));
        rgb = clamp(mix(vec3<f32>(luma), rgb, saturation), vec3<f32>(0.0), vec3<f32>(1.0));
    }

    // 5. FFmpeg colorbalance (shadows / midtones / highlights smooth weights).
    let s_adj = p1.xyz;
    let m_adj = p2.xyz;
    let h_adj = p3.xyz;
    if (dot(s_adj, s_adj) + dot(m_adj, m_adj) + dot(h_adj, h_adj) > 0.0000001) {
        let a = 0.25;
        let b = 0.333;
        let scale = 0.7;
        let sw = clamp((rgb - vec3<f32>(b)) / (-a) + vec3<f32>(0.5), vec3<f32>(0.0), vec3<f32>(1.0)) * scale;
        let mw = clamp((rgb - vec3<f32>(b)) / a + vec3<f32>(0.5), vec3<f32>(0.0), vec3<f32>(1.0))
            * clamp((rgb + vec3<f32>(b - 1.0)) / (-a) + vec3<f32>(0.5), vec3<f32>(0.0), vec3<f32>(1.0))
            * scale;
        let hw = clamp((rgb + vec3<f32>(b - 1.0)) / a + vec3<f32>(0.5), vec3<f32>(0.0), vec3<f32>(1.0)) * scale;
        rgb = clamp(rgb + s_adj * sw + m_adj * mw + h_adj * hw, vec3<f32>(0.0), vec3<f32>(1.0));
    }

    return rgb;
}

@fragment
fn fs_main(in: RuneShaderIn) -> @location(0) vec4<f32> {
    let base = rune_sample_srgb(in.uv);
    if (base.a <= 0.0) {
        return vec4<f32>(0.0);
    }

    var rgb = base.rgb;
    let p0 = u_rune.params[0];
    let p1 = u_rune.params[1];
    if (p1.w > 0.5) {
        rgb = orca_apply_grade(rgb, p0, p1, u_rune.params[2], u_rune.params[3]);
    }

    // Composite up to 4 active caption layers AFTER color grading in fitted video UV space.
    let meta = u_rune.params[4];
    let cap_count = u32(meta.z + 0.5);
    if (cap_count > 0u) {
        let vid_size = max(meta.xy, vec2<f32>(1.0));
        let el_size = max(u_rune.pixel_size, vec2<f32>(1.0));
        let fit_scale = min(el_size.x / vid_size.x, el_size.y / vid_size.y);
        let fit_size = vid_size * fit_scale;
        let fit_origin = (el_size - fit_size) * 0.5;
        let vid_uv = (in.uv * el_size - fit_origin) / fit_size;

        if (vid_uv.x >= 0.0 && vid_uv.y >= 0.0 && vid_uv.x <= 1.0 && vid_uv.y <= 1.0) {
            if (cap_count >= 1u) {
                let r0 = u_rune.params[5];
                if (vid_uv.x >= r0.x && vid_uv.y >= r0.y && vid_uv.x <= r0.x + r0.z && vid_uv.y <= r0.y + r0.w) {
                    let c0 = rune_tex0_srgb((vid_uv - r0.xy) / max(r0.zw, vec2<f32>(0.00001)));
                    rgb = mix(rgb, c0.rgb, c0.a);
                }
            }
            if (cap_count >= 2u) {
                let r1 = u_rune.params[6];
                if (vid_uv.x >= r1.x && vid_uv.y >= r1.y && vid_uv.x <= r1.x + r1.z && vid_uv.y <= r1.y + r1.w) {
                    let c1 = rune_tex1_srgb((vid_uv - r1.xy) / max(r1.zw, vec2<f32>(0.00001)));
                    rgb = mix(rgb, c1.rgb, c1.a);
                }
            }
            if (cap_count >= 3u) {
                let r2 = u_rune.params[7];
                if (vid_uv.x >= r2.x && vid_uv.y >= r2.y && vid_uv.x <= r2.x + r2.z && vid_uv.y <= r2.y + r2.w) {
                    let c2 = rune_tex2_srgb((vid_uv - r2.xy) / max(r2.zw, vec2<f32>(0.00001)));
                    rgb = mix(rgb, c2.rgb, c2.a);
                }
            }
            if (cap_count >= 4u) {
                let r3 = u_rune.params[8];
                if (vid_uv.x >= r3.x && vid_uv.y >= r3.y && vid_uv.x <= r3.x + r3.z && vid_uv.y <= r3.y + r3.w) {
                    let c3 = rune_tex3_srgb((vid_uv - r3.xy) / max(r3.zw, vec2<f32>(0.00001)));
                    rgb = mix(rgb, c3.rgb, c3.a);
                }
            }
        }
    }

    return rune_from_srgb(vec4<f32>(rgb, base.a));
}
"#;

/// Process-wide cached `ShaderSpec` so Rune compiles the WGSL pipeline at most once.
pub fn monitor_shader_spec() -> &'static ShaderSpec {
    static SPEC: OnceLock<ShaderSpec> = OnceLock::new();
    SPEC.get_or_init(|| ShaderSpec::new(MONITOR_WGSL))
}

/// Per-segment GPU color grade parameters for a half-open frame range `[first, end)`.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct GradeSpan {
    pub first: u64,
    pub end: u64,
    pub brightness: f32,
    pub contrast: f32,
    pub gamma: f32,
    pub saturation: f32,
    pub shadows: [f32; 3],
    pub midtones: [f32; 3],
    pub highlights: [f32; 3],
}

impl Default for GradeSpan {
    fn default() -> Self {
        Self {
            first: 0,
            end: 0,
            brightness: 1.0,
            contrast: 1.0,
            gamma: 1.0,
            saturation: 1.0,
            shadows: [0.0; 3],
            midtones: [0.0; 3],
            highlights: [0.0; 3],
        }
    }
}

impl GradeSpan {
    pub fn from_json(v: &Value) -> Self {
        let f = |k: &str, d: f32| v[k].as_f64().map(|x| x as f32).unwrap_or(d);
        Self {
            first: number(&v["first"]).max(0.0) as u64,
            end: number(&v["end"]).max(0.0) as u64,
            brightness: f("brightness", 1.0),
            contrast: f("contrast", 1.0),
            gamma: f("gamma", 1.0),
            saturation: f("saturation", 1.0),
            shadows: [f("rs", 0.0), f("gs", 0.0), f("bs", 0.0)],
            midtones: [f("rm", 0.0), f("gm", 0.0), f("bm", 0.0)],
            highlights: [f("rh", 0.0), f("gh", 0.0), f("bh", 0.0)],
        }
    }

    pub fn is_identity(&self) -> bool {
        (self.brightness - 1.0).abs() <= 1e-5
            && (self.contrast - 1.0).abs() <= 1e-5
            && (self.gamma - 1.0).abs() <= 1e-5
            && (self.saturation - 1.0).abs() <= 1e-5
            && self.shadows.iter().all(|v| v.abs() <= 1e-5)
            && self.midtones.iter().all(|v| v.abs() <= 1e-5)
            && self.highlights.iter().all(|v| v.abs() <= 1e-5)
    }
}

struct CachedCaption {
    pixels: Pixels,
    /// Normalized `[x0, y0, width, height]` inside video UV `[0..1]`.
    norm_rect: [f32; 4],
}

/// GPU shader state owned by a `Live` playback session.
///
/// Uniforms are backed by `rune::Live<[f32; 4]>` seqlock handles so grade transitions
/// across timeline cuts update at display rate without view rebuilds or shader recompiles.
pub struct GpuPipeline {
    width: f32,
    height: f32,
    grades: Vec<GradeSpan>,
    gpu_captions: bool,
    caption_cache: HashMap<usize, CachedCaption>,
    active_captions: Vec<(usize, Pixels, [f32; 4])>,
    u_bcgs: LiveVal<[f32; 4]>,
    u_shadows: LiveVal<[f32; 4]>,
    u_midtones: LiveVal<[f32; 4]>,
    u_highlights: LiveVal<[f32; 4]>,
    u_meta: LiveVal<[f32; 4]>,
    u_cap_rects: [LiveVal<[f32; 4]>; MAX_GPU_CAPTIONS],
}

impl GpuPipeline {
    pub fn from_plan(plan: &Value, captions_baked: bool) -> Self {
        let width = number(&plan["width"]).max(1.0) as f32;
        let height = number(&plan["height"]).max(1.0) as f32;
        let grades: Vec<GradeSpan> = list(&plan["gpu_grades"])
            .iter()
            .map(GradeSpan::from_json)
            .filter(|g| g.end > g.first && !g.is_identity())
            .collect();
        let has_captions = !list(&plan["captions"]).is_empty();
        let gpu_captions = !captions_baked && has_captions;
        Self {
            width,
            height,
            grades,
            gpu_captions,
            caption_cache: HashMap::new(),
            active_captions: Vec::new(),
            u_bcgs: LiveVal::new([1.0, 1.0, 1.0, 1.0]),
            u_shadows: LiveVal::new([0.0, 0.0, 0.0, 0.0]),
            u_midtones: LiveVal::new([0.0, 0.0, 0.0, 0.0]),
            u_highlights: LiveVal::new([0.0, 0.0, 0.0, 0.0]),
            u_meta: LiveVal::new([width, height, 0.0, 0.0]),
            u_cap_rects: std::array::from_fn(|_| LiveVal::new([0.0; 4])),
        }
    }

    /// True if this timeline uses GPU grading or GPU caption compositing.
    pub fn is_active(&self) -> bool {
        !self.grades.is_empty() || self.gpu_captions
    }

    /// True if this pipeline handles caption compositing on the GPU (no CPU blend needed).
    pub fn handles_captions(&self) -> bool {
        self.gpu_captions
    }

    /// Returns the grade span active at `frame`, or neutral identity.
    pub fn grade_at(&self, frame: u64) -> GradeSpan {
        self.grades
            .iter()
            .find(|g| frame >= g.first && frame < g.end)
            .copied()
            .unwrap_or_default()
    }

    /// Updates atomic GPU uniforms and active caption texture slots for `frame`.
    /// Returns `true` if the bound caption texture list changed (requiring a view refresh).
    pub fn sync_frame(&mut self, plan: &Value, frame: u64) -> Result<bool, String> {
        let g = self.grade_at(frame);
        let active_flag = if g.is_identity() { 0.0 } else { 1.0 };
        self.u_bcgs
            .set([g.brightness, g.contrast, g.gamma, g.saturation]);
        self.u_shadows
            .set([g.shadows[0], g.shadows[1], g.shadows[2], active_flag]);
        self.u_midtones
            .set([g.midtones[0], g.midtones[1], g.midtones[2], 0.0]);
        self.u_highlights
            .set([g.highlights[0], g.highlights[1], g.highlights[2], 0.0]);

        if !self.gpu_captions {
            return Ok(false);
        }

        let w = self.width as usize;
        let h = self.height as usize;
        let cues = list(&plan["captions"]);
        let mut next_ids: Vec<usize> = Vec::with_capacity(MAX_GPU_CAPTIONS);
        for (i, cue) in cues.iter().enumerate() {
            let first = number(&cue["first"]) as u64;
            let end = number(&cue["end"]) as u64;
            if frame >= first && frame < end {
                next_ids.push(i);
                if next_ids.len() == MAX_GPU_CAPTIONS {
                    break;
                }
            }
        }

        let changed = next_ids.len() != self.active_captions.len()
            || next_ids
                .iter()
                .zip(&self.active_captions)
                .any(|(id, (cur, _, _))| id != cur);

        if changed {
            self.active_captions.clear();
            for &i in &next_ids {
                if !self.caption_cache.contains_key(&i) {
                    let cue = &cues[i];
                    let b = &cue["box"];
                    let [l, t, r, bottom] = [0, 1, 2, 3].map(|k: usize| number(&b[k]) as usize);
                    if r > w || bottom > h || r <= l || bottom <= t {
                        return Err("Invalid caption bounds".into());
                    }
                    let cw = r - l;
                    let ch = bottom - t;
                    let mut bgra = std::fs::read(string(&cue["path"])).map_err(|e| e.to_string())?;
                    if bgra.len() != cw * ch * 4 {
                        return Err("Caption mask truncated".into());
                    }
                    // Convert BGRA -> straight-alpha RGBA in place once on load.
                    for px in bgra.chunks_exact_mut(4) {
                        px.swap(0, 2);
                    }
                    let pixels = Pixels::from_rgba(cw as u32, ch as u32, bgra);
                    let norm_rect = [
                        l as f32 / self.width,
                        t as f32 / self.height,
                        cw as f32 / self.width,
                        ch as f32 / self.height,
                    ];
                    self.caption_cache.insert(i, CachedCaption { pixels, norm_rect });
                }
                let entry = &self.caption_cache[&i];
                self.active_captions
                    .push((i, entry.pixels.clone(), entry.norm_rect));
            }
            for (slot, rect_uniform) in self.u_cap_rects.iter().enumerate() {
                if let Some((_, _, rect)) = self.active_captions.get(slot) {
                    rect_uniform.set(*rect);
                } else {
                    rect_uniform.set([0.0; 4]);
                }
            }
            self.u_meta
                .set([self.width, self.height, self.active_captions.len() as f32, 0.0]);
        }

        Ok(changed)
    }

    /// Wraps a `NativeSurface` inside a zero-fill child element with our WGSL shader attached
    /// when GPU grading or GPU captions are active, leaving monitor letterbox background untouched.
    pub fn wrap_surface(&self, surface: &rune::NativeSurface) -> El {
        let view = rune::el()
            .grow(1.)
            .w_full()
            .h_full()
            .native_surface(surface, SurfaceFit::Fit);
        if !self.is_active() {
            return view;
        }
        let uniforms = ShaderUniforms::new()
            .live_vec4(&self.u_bcgs)
            .live_vec4(&self.u_shadows)
            .live_vec4(&self.u_midtones)
            .live_vec4(&self.u_highlights)
            .live_vec4(&self.u_meta)
            .live_vec4(&self.u_cap_rects[0])
            .live_vec4(&self.u_cap_rects[1])
            .live_vec4(&self.u_cap_rects[2])
            .live_vec4(&self.u_cap_rects[3]);
        let mut shader = ElementShader::new(monitor_shader_spec()).uniforms(uniforms);
        for (_, pixels, _) in &self.active_captions {
            shader = shader.texture(pixels);
        }
        view.shader(shader)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn grade_span_lookup_and_identity() {
        let plan = json!({
            "width": 1920,
            "height": 1080,
            "gpu_grades": [
                {"first": 0, "end": 30, "brightness": 1.0, "contrast": 1.0, "gamma": 1.0, "saturation": 1.0},
                {"first": 30, "end": 90, "brightness": 0.65, "contrast": 1.15, "gamma": 1.0, "saturation": 1.2, "rm": 0.08}
            ],
            "captions": []
        });
        let mut gpu = GpuPipeline::from_plan(&plan, true);
        assert!(gpu.is_active());
        assert!(gpu.grade_at(10).is_identity());
        let g = gpu.grade_at(45);
        assert!(!g.is_identity());
        assert!((g.brightness - 0.65).abs() < 1e-5);
        assert!((g.contrast - 1.15).abs() < 1e-5);
        assert!((g.midtones[0] - 0.08).abs() < 1e-5);
        assert!(!gpu.sync_frame(&plan, 45).unwrap());
        assert!((gpu.u_bcgs.get()[0] - 0.65).abs() < 1e-5);
        assert_eq!(gpu.u_shadows.get()[3], 1.0);
        assert!(!gpu.sync_frame(&plan, 10).unwrap());
        assert_eq!(gpu.u_shadows.get()[3], 0.0);
    }

    #[test]
    fn neutral_plan_has_zero_shader_overhead() {
        let plan = json!({
            "width": 1280,
            "height": 720,
            "gpu_grades": [],
            "captions": []
        });
        let gpu = GpuPipeline::from_plan(&plan, true);
        assert!(!gpu.is_active());
        assert!(!gpu.handles_captions());
    }

    #[test]
    fn shader_spec_builds_cleanly() {
        let spec = monitor_shader_spec();
        assert_ne!(spec.content_hash(), 0);
        assert!(spec.source().contains("fn fs_main"));
        assert!(spec.source().contains("orca_apply_grade"));
    }

    #[test]
    fn gpu_shader_grades_video_and_composites_ungraded_caption() {
        use rune::native_surface::{ByteFrame, ColorInfo, Format};
        use rune::render::{Gpu, OFFSCREEN_FORMAT, Offscreen, Renderer};
        use rune::{Cx, Env, NativeSurface, Runtime};

        let Ok(gpu) = Gpu::try_new(rune::gpu::Instance::default(), None) else {
            return;
        };

        // Create a temporary 16x16 opaque white BGRA caption mask placed at [24, 24, 40, 40] in a 64x64 frame.
        let cap_path = std::env::temp_dir().join("orca_shader_test_cap.bgra");
        let cap_bytes = vec![255u8; 16 * 16 * 4];
        std::fs::write(&cap_path, &cap_bytes).unwrap();

        let plan = json!({
            "width": 64,
            "height": 64,
            "gpu_grades": [
                {"first": 0, "end": 10, "brightness": 0.5, "contrast": 1.0, "gamma": 1.0, "saturation": 1.0}
            ],
            "captions": [
                {"path": cap_path.to_string_lossy(), "box": [24, 24, 40, 40], "first": 0, "end": 10}
            ]
        });

        let surface = NativeSurface::new();
        // Solid bright red BGRX frame (B=0, G=0, R=255, X=255).
        let mut frame = vec![0u8; 64 * 64 * 4];
        for px in frame.chunks_exact_mut(4) {
            px[2] = 255;
            px[3] = 255;
        }
        surface
            .push_bytes(
                ByteFrame {
                    width: 64,
                    height: 64,
                    format: Format::Bgrx,
                    color: ColorInfo::default(),
                    planes: [frame, Vec::new()],
                },
                1,
            )
            .unwrap();

        let mut pipeline = GpuPipeline::from_plan(&plan, false);
        assert!(pipeline.is_active());
        assert!(pipeline.handles_captions());
        assert!(pipeline.sync_frame(&plan, 0).unwrap());

        struct Harness {
            surface: NativeSurface,
            pipeline: GpuPipeline,
        }
        fn view(s: &Harness, _: &mut Cx<Harness>) -> El {
            rune::col()
                .size(64.0, 64.0)
                .child(s.pipeline.wrap_surface(&s.surface))
        }

        let mut rt = Runtime::new(
            Harness { surface, pipeline },
            view,
            (64.0, 64.0),
            Env {
                scale: 1.0,
                system_dark: true,
            },
        );
        let mut renderer = Renderer::new(&gpu.device, OFFSCREEN_FORMAT);
        let target = Offscreen::new(&gpu.device, 64, 64);

        // Allow async WGSL worker compilation to settle, then render final frame.
        let mut rgba = Vec::new();
        for _ in 0..40 {
            rt.frame(1.0 / 60.0);
            renderer.render_runtime_to_offscreen(&gpu.device, &gpu.queue, &target, &mut rt);
            rgba = target.read(&gpu.device);
            let vid_px = {
                let i = (8 * 64 + 8) * 4;
                [rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3]]
            };
            if vid_px[0] < 180 {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(15));
        }
        let _ = std::fs::remove_file(&cap_path);

        let vid_px = {
            let i = (8 * 64 + 8) * 4;
            [rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3]]
        };
        let cap_px = {
            let i = (32 * 64 + 32) * 4;
            [rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3]]
        };

        // Graded red pixel: MLT brightness=0.5 darkens R=255 down to ~110..145.
        assert!(
            vid_px[0] >= 90 && vid_px[0] <= 155 && vid_px[1] < 25 && vid_px[2] < 25,
            "expected GPU-graded dark red at (8,8), got {vid_px:?}"
        );
        // Caption pixel at (32,32): composited AFTER grading, stays bright ungraded white!
        assert!(
            cap_px[0] >= 245 && cap_px[1] >= 245 && cap_px[2] >= 245,
            "expected crisp ungraded white caption at (32,32), got {cap_px:?}"
        );
    }
}
