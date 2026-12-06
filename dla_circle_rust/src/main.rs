// Diffusion-limited aggregation (DLA) grows clusters by random walkers sticking on contact.
// See: https://en.wikipedia.org/wiki/Diffusion-limited_aggregation

use ::rand::{Rng, rng};
use clap::{ArgAction, Parser, ValueEnum};
use macroquad::prelude::*;

const DEFAULT_WIDTH: i32 = 800;
const DEFAULT_HEIGHT: i32 = 600;
const DEFAULT_STEPS_PER_FRAME: usize = 4000;
const TITLE_UPDATE_INTERVAL: f64 = 0.25;
const START_HIT_STREAK_LIMIT: u32 = 1000;
const HUD_HEIGHT: i32 = 44;

const WALK_STEP_CHOICES_8: [(i32, i32); 8] = [
    (-1, -1),
    (0, -1),
    (1, -1),
    (-1, 0),
    (1, 0),
    (-1, 1),
    (0, 1),
    (1, 1),
];
const WALK_STEP_CHOICES_4: [(i32, i32); 4] = [(0, -1), (-1, 0), (1, 0), (0, 1)];

const WHITE: Color = color_u8!(255, 255, 255, 255);
const BASE_PALETTE: [[u8; 3]; 8] = [
    [255, 80, 80],
    [255, 170, 80],
    [255, 230, 80],
    [150, 255, 90],
    [90, 230, 255],
    [120, 170, 255],
    [200, 120, 255],
    [255, 120, 200],
];

#[derive(Clone, Copy, Debug, ValueEnum, PartialEq, Eq)]
enum SpawnMode {
    Boundary,
    Anywhere,
}

#[derive(Clone, Copy, Debug, ValueEnum, PartialEq, Eq)]
enum ColorSource {
    Spawn,
    Stuck,
}

#[derive(Clone, Copy, Debug, ValueEnum, PartialEq, Eq)]
enum PaletteMode {
    Fixed,
    Random,
}

#[derive(Parser, Debug)]
#[command(about = "DLA circle random-walk growth (Rust + macroquad)")]
struct Args {
    #[arg(long)]
    width: Option<i32>,

    #[arg(long)]
    height: Option<i32>,

    #[arg(long, default_value_t = 8, value_parser = clap::value_parser!(u8).range(4..=8))]
    dirs: u8,

    #[arg(long, value_enum, default_value_t = SpawnMode::Boundary)]
    spawn_mode: SpawnMode,

    #[arg(long, action = ArgAction::SetTrue)]
    dynamic_spawn: bool,

    #[arg(long, default_value_t = 6)]
    dynamic_spawn_margin: i32,

    #[arg(long, action = ArgAction::SetTrue)]
    color: bool,

    #[arg(long, value_enum, default_value_t = ColorSource::Spawn)]
    color_source: ColorSource,

    #[arg(long, value_enum, default_value_t = PaletteMode::Random)]
    palette_mode: PaletteMode,

    #[arg(long, default_value_t = 0)]
    max_walk_steps: u32,

    #[arg(long, default_value_t = DEFAULT_STEPS_PER_FRAME)]
    steps_per_frame: usize,

    #[arg(long, default_value_t = 1)]
    render_every: usize,

    #[arg(long, default_value_t = START_HIT_STREAK_LIMIT)]
    start_hit_streak: u32,

    #[arg(long, action = ArgAction::SetTrue)]
    batch: bool,

    #[arg(long, action = ArgAction::SetTrue)]
    exit_on_complete: bool,

    #[arg(long, default_value_t = true, action = ArgAction::Set)]
    stop_on_boundary: bool,

    #[arg(long, action = ArgAction::SetTrue)]
    bench: bool,

    #[arg(long, default_value_t = 1.0)]
    bench_interval: f64,

    #[arg(long, default_value_t = true, action = ArgAction::Set)]
    render: bool,

    #[arg(long, action = ArgAction::SetTrue)]
    no_render: bool,

    #[arg(long, default_value_t = 8)]
    n_walkers: usize,
}

struct Geometry {
    w: i32,
    h: i32,
    cx: i32,
    cy: i32,
    radius: i32,
    in_circle: Vec<u8>,
    boundary_mask: Vec<u8>,
    shell_of_i: Vec<i32>,
    circle_pixels: Vec<usize>,
    boundary_pixels: Vec<usize>,
    shell_flat: Vec<usize>,
    shell_starts: Vec<usize>,
    shell_lens: Vec<usize>,
    prev_nonempty: Vec<i32>,
    next_nonempty: Vec<i32>,
}

struct RunState {
    lit: Vec<u8>,
    // GPU-side render target: pixels are drawn directly here, avoiding CPU→GPU
    // texture uploads. pending_pixels accumulates newly-stuck pixels between
    // render_scene calls, then is flushed as draw_rectangle calls to the render
    // target (cheap vertex data upload vs. full 1.92 MB texture upload).
    render_target: RenderTarget,
    pending_pixels: Vec<(f32, f32, Color)>,
    // Multi-walker state: one slot per walker, -1/None = inactive
    walker_is: Vec<Option<usize>>,
    prev_is: Vec<isize>,
    walker_steps_arr: Vec<u32>,
    spawn_shells: Vec<Option<i32>>,
    start_hit_streak: u32,
    lit_count: usize,
    max_shell_reached: i32,
    palette: [[u8; 3]; 8],
    paused_for_restart: bool,
    run_start_time: f64,
    done_elapsed: Option<f64>,
    batch_count: u64,
}

#[inline(always)]
fn xs64(state: &mut u64) -> u64 {
    let mut x = *state;
    x ^= x << 13;
    x ^= x >> 7;
    x ^= x << 17;
    *state = x;
    x
}

#[inline(always)]
fn xs_usize(state: &mut u64, n: usize) -> usize {
    (xs64(state) as usize) % n
}

fn window_conf() -> Conf {
    Conf {
        window_title: "DLA Circle (Rust)".to_string(),
        window_width: DEFAULT_WIDTH,
        window_height: DEFAULT_HEIGHT,
        window_resizable: true,
        high_dpi: false,
        ..Default::default()
    }
}

#[inline]
fn idx_of(x: i32, y: i32, w: i32) -> usize {
    (y * w + x) as usize
}

#[inline]
fn color_for_shell(shell: i32, radius: i32, palette: &[[u8; 3]; 8]) -> [u8; 3] {
    if radius <= 0 {
        return palette[0];
    }
    let last = (palette.len() - 1) as i32;
    let mut idx = (shell * last) / radius;
    if idx < 0 {
        idx = 0;
    }
    if idx > last {
        idx = last;
    }
    palette[idx as usize]
}

fn hsv_to_rgb(h_deg: f32, s: f32, v: f32) -> [u8; 3] {
    let h = (h_deg % 360.0 + 360.0) % 360.0;
    let c = v * s;
    let x = c * (1.0 - (((h / 60.0) % 2.0) - 1.0).abs());
    let m = v - c;
    let (r1, g1, b1) = if h < 60.0 {
        (c, x, 0.0)
    } else if h < 120.0 {
        (x, c, 0.0)
    } else if h < 180.0 {
        (0.0, c, x)
    } else if h < 240.0 {
        (0.0, x, c)
    } else if h < 300.0 {
        (x, 0.0, c)
    } else {
        (c, 0.0, x)
    };
    let r = ((r1 + m) * 255.0).clamp(0.0, 255.0) as u8;
    let g = ((g1 + m) * 255.0).clamp(0.0, 255.0) as u8;
    let b = ((b1 + m) * 255.0).clamp(0.0, 255.0) as u8;
    [r, g, b]
}

fn generate_palette<R: Rng>(rng: &mut R) -> [[u8; 3]; 8] {
    let start_hue = rng.random_range(0.0_f32..360.0_f32);
    let hue_step = rng.random_range(18.0_f32..52.0_f32);
    let sat = rng.random_range(0.55_f32..0.9_f32);
    let val_start = rng.random_range(0.72_f32..0.92_f32);
    let val_end = rng.random_range(0.85_f32..1.0_f32);

    let mut palette = [[255_u8, 255_u8, 255_u8]; 8];
    for (i, color) in palette.iter_mut().enumerate() {
        let t = i as f32 / 7.0;
        let hue = start_hue + hue_step * i as f32;
        let val = val_start + (val_end - val_start) * t;
        *color = hsv_to_rgb(hue, sat, val);
    }
    palette
}

fn format_duration(seconds: f64) -> String {
    let total = seconds.max(0.0) as i64;
    let h = total / 3600;
    let m = (total % 3600) / 60;
    let s = total % 60;
    if h > 0 {
        format!("{h:02}:{m:02}:{s:02}")
    } else {
        format!("{m:02}:{s:02}")
    }
}

fn build_circle_mask(w: i32, h: i32) -> Geometry {
    let sim_top = HUD_HEIGHT.min(h.saturating_sub(1));
    let sim_height = (h - sim_top).max(10);
    let cx = w / 2;
    let cy = sim_top + sim_height / 2;
    let radius = (w.min(sim_height) / 2 - 20).max(10);

    let len = (w * h) as usize;
    let mut in_circle = vec![0_u8; len];
    let mut boundary_mask = vec![0_u8; len];
    let mut shell_of_i = vec![-1_i32; len];
    let mut circle_pixels = Vec::with_capacity(len / 2);
    let mut boundary_pixels = Vec::with_capacity((radius * 10).max(1) as usize);
    let mut shell_pixels = vec![Vec::<usize>::new(); (radius + 1) as usize];
    let mut prev_nonempty = vec![-1_i32; (radius + 1) as usize];
    let mut next_nonempty = vec![-1_i32; (radius + 1) as usize];

    let r2 = radius * radius;
    let inner_r = (radius - 2).max(0);
    let inner2 = inner_r * inner_r;

    for y in sim_top..(sim_top + sim_height) {
        let dy = y - cy;
        let dy2 = dy * dy;
        for x in 0..w {
            let dx = x - cx;
            let d2 = dx * dx + dy2;
            if d2 <= r2 {
                let i = idx_of(x, y, w);
                in_circle[i] = 1;
                circle_pixels.push(i);
                let shell = ((d2 as f32).sqrt() as i32).min(radius).max(0);
                shell_of_i[i] = shell;
                shell_pixels[shell as usize].push(i);
                if d2 >= inner2 {
                    boundary_mask[i] = 1;
                    boundary_pixels.push(i);
                }
            }
        }
    }
    let mut last = -1_i32;
    for s in 0..=radius {
        if !shell_pixels[s as usize].is_empty() {
            last = s;
        }
        prev_nonempty[s as usize] = last;
    }
    last = -1_i32;
    for s in (0..=radius).rev() {
        if !shell_pixels[s as usize].is_empty() {
            last = s;
        }
        next_nonempty[s as usize] = last;
    }

    let shell_count = (radius + 1) as usize;
    let mut shell_starts = vec![0_usize; shell_count];
    let mut shell_lens = vec![0_usize; shell_count];
    let mut shell_flat = Vec::<usize>::with_capacity(circle_pixels.len());
    let mut cursor = 0_usize;
    for s in 0..shell_count {
        let shell = &shell_pixels[s];
        shell_starts[s] = cursor;
        shell_lens[s] = shell.len();
        shell_flat.extend_from_slice(shell);
        cursor += shell.len();
    }

    Geometry {
        w,
        h,
        cx,
        cy,
        radius,
        in_circle,
        boundary_mask,
        shell_of_i,
        circle_pixels,
        boundary_pixels,
        shell_flat,
        shell_starts,
        shell_lens,
        prev_nonempty,
        next_nonempty,
    }
}

// Camera that maps pixel coordinates (y=0 top) into the render target.
// Positive zoom with y-origin at top-left; flip_y=true when blitting to screen.
fn rt_camera(geom: &Geometry, rt: &RenderTarget) -> Camera2D {
    Camera2D {
        zoom: vec2(2.0 / geom.w as f32, 2.0 / geom.h as f32),
        target: vec2(geom.w as f32 / 2.0, geom.h as f32 / 2.0),
        render_target: Some(rt.clone()),
        ..Default::default()
    }
}

// y coordinate in render-target space (OpenGL y-up → flip screen y-down).
#[inline(always)]
fn rt_y(y: f32, h: i32) -> f32 {
    (h - 1) as f32 - y
}

fn init_render_target(geom: &Geometry) -> RenderTarget {
    let rt = render_target(geom.w as u32, geom.h as u32);
    rt.texture.set_filter(FilterMode::Nearest);
    set_camera(&rt_camera(geom, &rt));
    clear_background(BLACK);
    let h = geom.h;
    for &i in &geom.boundary_pixels {
        let x = ((i as i32) % geom.w) as f32;
        let y = rt_y(((i as i32) / geom.w) as f32, h);
        draw_rectangle(x, y, 1.0, 1.0, color_u8!(220, 40, 40, 255));
    }
    draw_rectangle(
        geom.cx as f32,
        rt_y(geom.cy as f32, h),
        1.0,
        1.0,
        WHITE,
    );
    set_default_camera();
    rt
}

fn render_scene(
    geom: &Geometry,
    state: &mut RunState,
    fps: i32,
    elapsed_now: f64,
    paused: bool,
    saved_recent: bool,
    show_hud: bool,
    options_text: Option<&str>,
    flush_rt: bool,
) {
    // Flush newly-stuck pixels onto the GPU render target (camera switch + tiny
    // vertex upload). Only done every render_every frames, not every frame, to
    // keep GL state-change overhead low.
    if flush_rt && !state.pending_pixels.is_empty() {
        set_camera(&rt_camera(geom, &state.render_target));
        for &(px, py, color) in &state.pending_pixels {
            draw_rectangle(px, py, 1.0, 1.0, color);
        }
        state.pending_pixels.clear();
        set_default_camera();
    }
    clear_background(BLACK);
    draw_texture_ex(
        &state.render_target.texture,
        0.0,
        0.0,
        WHITE,
        DrawTextureParams { flip_y: true, ..Default::default() },
    );
    if show_hud {
        draw_rectangle(
            0.0,
            0.0,
            geom.w as f32,
            HUD_HEIGHT as f32,
            color_u8!(12, 12, 12, 255),
        );
        draw_line(
            0.0,
            HUD_HEIGHT as f32,
            geom.w as f32,
            HUD_HEIGHT as f32,
            1.0,
            color_u8!(60, 60, 60, 255),
        );
        let mode = if paused { "Done" } else { "Growing" };
        let status = if paused {
            format!(
                "{mode} | Time {} | Lit {} | ESC/Q quit, S save",
                format_duration(elapsed_now),
                state.lit_count
            )
        } else {
            format!(
                "{mode} | Time {} | Lit {} | FPS {:>5.1} | ESC/Q quit, S save",
                format_duration(elapsed_now),
                state.lit_count,
                fps as f32
            )
        };
        draw_text(&status, 8.0, 18.0, 18.0, WHITE);
        if saved_recent {
            let badge_w = 22.0;
            let badge_h = 16.0;
            let badge_x = (geom.w as f32 - badge_w - 8.0).max(8.0);
            let badge_y = 4.0;
            draw_rectangle(
                badge_x,
                badge_y,
                badge_w,
                badge_h,
                color_u8!(20, 35, 20, 255),
            );
            draw_rectangle_lines(
                badge_x,
                badge_y,
                badge_w,
                badge_h,
                1.0,
                color_u8!(90, 180, 90, 255),
            );
            draw_circle(
                badge_x + badge_w / 2.0,
                badge_y + badge_h / 2.0,
                4.0,
                color_u8!(140, 255, 140, 255),
            );
        }
        if let Some(opts) = options_text {
            draw_text(opts, 8.0, 36.0, 16.0, color_u8!(200, 200, 200, 255));
        }
    }
}

fn reset_run<R: Rng>(
    geom: &Geometry,
    batch_count: u64,
    palette_mode: PaletteMode,
    n_walkers: usize,
    rng: &mut R,
) -> RunState {
    let mut lit = vec![0_u8; (geom.w * geom.h) as usize];
    let center_i = idx_of(geom.cx, geom.cy, geom.w);
    lit[center_i] = 1;
    let rt = init_render_target(geom);
    let palette = if palette_mode == PaletteMode::Random {
        generate_palette(rng)
    } else {
        BASE_PALETTE
    };

    RunState {
        lit,
        render_target: rt,
        pending_pixels: Vec::new(),
        walker_is: vec![None; n_walkers],
        prev_is: vec![-1isize; n_walkers],
        walker_steps_arr: vec![0u32; n_walkers],
        spawn_shells: vec![None; n_walkers],
        start_hit_streak: 0,
        lit_count: 1,
        max_shell_reached: 0,
        palette,
        paused_for_restart: false,
        run_start_time: get_time(),
        done_elapsed: None,
        batch_count,
    }
}

#[inline(always)]
fn has_lit_neighbor(
    i: usize,
    x: i32,
    y: i32,
    lit: &[u8],
    skip_i: isize,
    dirs: u8,
    w: i32,
    h: i32,
) -> bool {
    let wi = w as isize;
    let ii = i as isize;

    if dirs == 4 {
        if y > 0 {
            let up = ii - wi;
            if up != skip_i && lit[up as usize] != 0 {
                return true;
            }
        }
        if x > 0 {
            let lf = ii - 1;
            if lf != skip_i && lit[lf as usize] != 0 {
                return true;
            }
        }
        if x < w - 1 {
            let rt = ii + 1;
            if rt != skip_i && lit[rt as usize] != 0 {
                return true;
            }
        }
        if y < h - 1 {
            let dn = ii + wi;
            if dn != skip_i && lit[dn as usize] != 0 {
                return true;
            }
        }
        return false;
    }

    if y > 0 {
        let up = ii - wi;
        if up != skip_i && lit[up as usize] != 0 {
            return true;
        }
        if x > 0 {
            let ul = up - 1;
            if ul != skip_i && lit[ul as usize] != 0 {
                return true;
            }
        }
        if x < w - 1 {
            let ur = up + 1;
            if ur != skip_i && lit[ur as usize] != 0 {
                return true;
            }
        }
    }
    if x > 0 {
        let lf = ii - 1;
        if lf != skip_i && lit[lf as usize] != 0 {
            return true;
        }
    }
    if x < w - 1 {
        let rt = ii + 1;
        if rt != skip_i && lit[rt as usize] != 0 {
            return true;
        }
    }
    if y < h - 1 {
        let dn = ii + wi;
        if dn != skip_i && lit[dn as usize] != 0 {
            return true;
        }
        if x > 0 {
            let dl = dn - 1;
            if dl != skip_i && lit[dl as usize] != 0 {
                return true;
            }
        }
        if x < w - 1 {
            let dr = dn + 1;
            if dr != skip_i && lit[dr as usize] != 0 {
                return true;
            }
        }
    }

    false
}

fn update_title(fps: i32, lit_count: usize, paused: bool, elapsed: f64) {
    let _ = (fps, lit_count, paused, elapsed);
}

fn save_png(
    geom: &Geometry,
    state: &mut RunState,
    elapsed: Option<f64>,
    lit_count: Option<usize>,
    options_text: &str,
) {
    let elapsed_now = elapsed.unwrap_or(0.0);
    render_scene(
        geom,
        state,
        0,
        elapsed_now,
        false,
        false,
        true,
        Some(options_text),
        true,
    );
    let ts = chrono_like_timestamp();
    let fname = format!("dla_circle_{ts}.png");
    let image = get_screen_data();
    image.export_png(&fname);

    if let (Some(e), Some(lit)) = (elapsed, lit_count) {
        println!("Saved {fname} (Time {}, Lit {lit})", format_duration(e));
    } else {
        println!("Saved {fname}");
    }
}

fn chrono_like_timestamp() -> String {
    use std::time::{SystemTime, UNIX_EPOCH};

    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64;

    // UTC timestamp in YYYYMMDD-HHMMSS format without external crates.
    let days = now / 86_400;
    let mut rem = now % 86_400;
    if rem < 0 {
        rem += 86_400;
    }
    let hour = rem / 3600;
    let minute = (rem % 3600) / 60;
    let second = rem % 60;

    // Civil date from days since 1970-01-01 (Howard Hinnant algorithm).
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = mp + if mp < 10 { 3 } else { -9 };
    let year = y + if m <= 2 { 1 } else { 0 };

    format!(
        "{:04}{:02}{:02}-{:02}{:02}{:02}",
        year, m, d, hour, minute, second
    )
}

#[macroquad::main(window_conf)]
async fn main() {
    let args = Args::parse();
    if args.width.is_some() != args.height.is_some() {
        eprintln!("error: --width and --height must be provided together (or neither).");
        std::process::exit(2);
    }
    let mut width = args.width.unwrap_or(DEFAULT_WIDTH).max(100);
    let mut height = args.height.unwrap_or(DEFAULT_HEIGHT).max(100);
    let dirs = if args.dirs == 4 { 4 } else { 8 };
    let dynamic_spawn_margin = args.dynamic_spawn_margin.max(0);
    let start_hit_streak_limit = args.start_hit_streak.max(1);
    let steps_per_frame = args.steps_per_frame.max(1);
    let render_every = args.render_every.max(1);
    let render_enabled = args.render && !args.no_render;
    let n_walkers = args.n_walkers.max(1);

    if args.spawn_mode == SpawnMode::Anywhere {
        println!("Note: --start-hit-streak is ignored when --spawn-mode anywhere is selected.");
    }
    let hit_text = if args.spawn_mode == SpawnMode::Anywhere {
        "n/a".to_string()
    } else {
        start_hit_streak_limit.to_string()
    };
    let options_text = format!(
        "dirs={} spawn={} stop_edge={} steps={} render_every={} max_walk={} hit_streak={} dyn_spawn={} dyn_margin={} color={} color_src={} palette={} n_walkers={} bench={} bench_interval={:.2} render={} exit_on_complete={}",
        dirs,
        if args.spawn_mode == SpawnMode::Boundary {
            "boundary"
        } else {
            "anywhere"
        },
        if args.stop_on_boundary { "on" } else { "off" },
        steps_per_frame,
        render_every,
        args.max_walk_steps,
        hit_text,
        if args.dynamic_spawn { "on" } else { "off" },
        dynamic_spawn_margin,
        if args.color { "on" } else { "off" },
        if args.color_source == ColorSource::Spawn {
            "spawn"
        } else {
            "stuck"
        },
        if args.palette_mode == PaletteMode::Random {
            "random"
        } else {
            "fixed"
        },
        n_walkers,
        if args.bench { "on" } else { "off" },
        args.bench_interval.max(0.1),
        if render_enabled { "on" } else { "off" },
        if args.exit_on_complete && !args.batch {
            "on"
        } else {
            "off"
        },
    );

    request_new_screen_size(width as f32, height as f32);
    next_frame().await;

    let mut rng = rng();
    let mut xs: u64 = rng.random::<u64>() | 1; // XorShift64 state; must be non-zero
    let mut geom = build_circle_mask(width, height);
    let mut state = reset_run(&geom, 0, args.palette_mode, n_walkers, &mut rng);

    let walk_step_choices: &[(i32, i32)] = if dirs == 4 {
        &WALK_STEP_CHOICES_4
    } else {
        &WALK_STEP_CHOICES_8
    };
    let step_count = walk_step_choices.len();
    let step_mask = (step_count - 1) as u64; // 4 or 8, both powers of 2

    let mut next_title_at = 0.0_f64;
    let mut last_title_state = (false, 0_usize, 0_i32, 0_i64, 0_u64);
    let mut saved_notice_until = 0.0_f64;
    let mut sim_frames = 0_u64;
    let mut run_steps_total = 0_u64;
    let mut run_sticks_total = 0_u64;
    let mut bench_window_steps = 0_u64;
    let mut bench_window_sticks = 0_u64;
    let mut bench_last_at = state.run_start_time;

    // Hoist loop-invariant flags so the compiler can treat them as constants.
    let flag_bench = args.bench;
    let flag_dynamic_spawn = args.dynamic_spawn;
    let flag_stop_on_boundary = args.stop_on_boundary;
    let flag_max_walk_steps = args.max_walk_steps;
    let flag_color = args.color;
    let flag_color_source_spawn = args.color_source == ColorSource::Spawn;
    let flag_spawn_anywhere = args.spawn_mode == SpawnMode::Anywhere;
    let flag_spawn_boundary = args.spawn_mode == SpawnMode::Boundary;
    let mut last_event_poll = 0.0_f64;

    loop {
        if is_key_pressed(KeyCode::Escape) || is_key_pressed(KeyCode::Q) {
            break;
        }

        if is_key_pressed(KeyCode::S) {
            if render_enabled {
                let elapsed_now = state
                    .done_elapsed
                    .unwrap_or_else(|| get_time() - state.run_start_time);
                let lit_count = state.lit_count;
                save_png(
                    &geom,
                    &mut state,
                    Some(elapsed_now),
                    Some(lit_count),
                    &options_text,
                );
                saved_notice_until = get_time() + 2.0;
            } else {
                println!("Save skipped: --no-render mode does not maintain a drawable frame.");
            }
        }

        let current_w = screen_width().round() as i32;
        let current_h = screen_height().round() as i32;
        if current_w != width || current_h != height {
            width = current_w.max(100);
            height = current_h.max(100);
            geom = build_circle_mask(width, height);
            state = reset_run(&geom, state.batch_count, args.palette_mode, n_walkers, &mut rng);
            saved_notice_until = 0.0;
            run_steps_total = 0;
            run_sticks_total = 0;
            bench_window_steps = 0;
            bench_window_sticks = 0;
            bench_last_at = state.run_start_time;
            last_title_state = (false, 0, 0, 0, state.batch_count);
            next_title_at = 0.0;
            println!("Window resized to {width}x{height}; restarting run.");
        }

        if state.paused_for_restart {
            if !args.batch && (args.exit_on_complete || !render_enabled) {
                if state.done_elapsed.is_none() {
                    state.done_elapsed = Some(get_time() - state.run_start_time);
                }
                break;
            }
            if args.batch {
                let done = state
                    .done_elapsed
                    .unwrap_or_else(|| get_time() - state.run_start_time);
                let lit_count = state.lit_count;
                if render_enabled {
                    save_png(
                        &geom,
                        &mut state,
                        Some(done),
                        Some(lit_count),
                        &options_text,
                    );
                } else {
                    println!("Save skipped: --no-render mode does not maintain a drawable frame.");
                }
                state.batch_count += 1;
                state = reset_run(&geom, state.batch_count, args.palette_mode, n_walkers, &mut rng);
                saved_notice_until = 0.0;
                run_steps_total = 0;
                run_sticks_total = 0;
                bench_window_steps = 0;
                bench_window_sticks = 0;
                bench_last_at = state.run_start_time;
            } else {
                if is_key_pressed(KeyCode::Enter)
                    || is_key_pressed(KeyCode::Space)
                    || is_key_pressed(KeyCode::R)
                    || is_mouse_button_pressed(MouseButton::Left)
                    || is_mouse_button_pressed(MouseButton::Right)
                {
                    state = reset_run(&geom, state.batch_count, args.palette_mode, n_walkers, &mut rng);
                    saved_notice_until = 0.0;
                    run_steps_total = 0;
                    run_sticks_total = 0;
                    bench_window_steps = 0;
                    bench_window_sticks = 0;
                    bench_last_at = state.run_start_time;
                }

                let now = get_time();
                let elapsed_now = state
                    .done_elapsed
                    .unwrap_or_else(|| now - state.run_start_time);
                let title_state = (
                    true,
                    state.lit_count,
                    get_fps(),
                    elapsed_now as i64,
                    state.batch_count,
                );
                if render_enabled && now >= next_title_at && title_state != last_title_state {
                    update_title(get_fps(), state.lit_count, true, elapsed_now);
                    last_title_state = title_state;
                    next_title_at = now + TITLE_UPDATE_INTERVAL;
                }
                if render_enabled {
                    render_scene(
                        &geom,
                        &mut state,
                        get_fps(),
                        elapsed_now,
                        true,
                        now < saved_notice_until,
                        true,
                        None,
                        true,
                    );
                }

                next_frame().await;
                continue;
            }
        }

        let w = geom.w;
        let h = geom.h;

        // Round-robin through n_walkers slots: step_idx % n_walkers gives the active slot.
        for step_idx in 0..steps_per_frame {
            let wi = step_idx % n_walkers;
            if flag_bench {
                run_steps_total += 1;
                bench_window_steps += 1;
            }
            if state.walker_is[wi].is_none() {
                let candidate_i = if flag_dynamic_spawn && !geom.circle_pixels.is_empty() {
                    let mut target_shell = state.max_shell_reached + dynamic_spawn_margin;
                    if target_shell > geom.radius {
                        target_shell = geom.radius;
                    }
                    let lo = geom.prev_nonempty[target_shell as usize];
                    let hi = geom.next_nonempty[target_shell as usize];
                    if lo == -1 && hi == -1 {
                        let idx = xs_usize(&mut xs, geom.circle_pixels.len());
                        geom.circle_pixels[idx]
                    } else {
                        let chosen_shell = if lo == -1 {
                            hi as usize
                        } else if hi == -1 {
                            lo as usize
                        } else {
                            let lo_dist = target_shell - lo;
                            let hi_dist = hi - target_shell;
                            if lo_dist < hi_dist {
                                lo as usize
                            } else if hi_dist < lo_dist {
                                hi as usize
                            } else if xs64(&mut xs) & 1 == 0 {
                                lo as usize
                            } else {
                                hi as usize
                            }
                        };
                        let start = geom.shell_starts[chosen_shell];
                        let len = geom.shell_lens[chosen_shell];
                        geom.shell_flat[start + xs_usize(&mut xs, len)]
                    }
                } else {
                    let pool: &[usize] = if flag_spawn_boundary {
                        &geom.boundary_pixels
                    } else {
                        &geom.circle_pixels
                    };
                    let idx = xs_usize(&mut xs, pool.len());
                    pool[idx]
                };

                if state.lit[candidate_i] != 0 {
                    if !flag_spawn_anywhere {
                        state.start_hit_streak += 1;
                        if state.start_hit_streak >= start_hit_streak_limit {
                            state.done_elapsed = Some(get_time() - state.run_start_time);
                            println!(
                                "Run complete in {}",
                                format_duration(state.done_elapsed.unwrap_or(0.0))
                            );
                            if flag_bench {
                                let done = state.done_elapsed.unwrap_or(0.0);
                                let avg_steps = if done > 0.0 {
                                    run_steps_total as f64 / done
                                } else {
                                    0.0
                                };
                                let avg_sticks = if done > 0.0 {
                                    run_sticks_total as f64 / done
                                } else {
                                    0.0
                                };
                                println!(
                                    "[bench] total_steps={} total_sticks={} avg_steps/s={:.0} avg_sticks/s={:.0}",
                                    run_steps_total, run_sticks_total, avg_steps, avg_sticks
                                );
                            }
                            state.paused_for_restart = true;
                            break;
                        }
                    }
                    continue;
                }

                state.walker_is[wi] = Some(candidate_i);
                state.spawn_shells[wi] = Some(geom.shell_of_i[candidate_i]);
                state.prev_is[wi] = -1;
                state.walker_steps_arr[wi] = 0;
                if !flag_spawn_anywhere {
                    state.start_hit_streak = 0;
                }
            }

            let walker_i = state.walker_is[wi].expect("walker should exist");
            let x = (walker_i as i32) % w;
            let y = (walker_i as i32) / w;

            if state.lit[walker_i] == 0
                && has_lit_neighbor(walker_i, x, y, &state.lit, state.prev_is[wi], dirs, w, h)
            {
                state.lit[walker_i] = 1;
                state.lit_count += 1;
                if flag_bench {
                    run_sticks_total += 1;
                    bench_window_sticks += 1;
                }
                let stuck_shell = geom.shell_of_i[walker_i];
                if render_enabled {
                    let pixel_color = if flag_color {
                        let color_shell = if flag_color_source_spawn {
                            state.spawn_shells[wi].unwrap_or(stuck_shell)
                        } else {
                            stuck_shell
                        };
                        color_for_shell(color_shell, geom.radius, &state.palette)
                    } else {
                        [255, 255, 255]
                    };
                    state.pending_pixels.push((
                        x as f32,
                        rt_y(y as f32, geom.h),
                        color_u8!(pixel_color[0], pixel_color[1], pixel_color[2], 255),
                    ));
                }
                if stuck_shell > state.max_shell_reached {
                    state.max_shell_reached = stuck_shell;
                }

                if flag_stop_on_boundary && geom.boundary_mask[walker_i] != 0 {
                    state.done_elapsed = Some(get_time() - state.run_start_time);
                    println!(
                        "Run complete in {}",
                        format_duration(state.done_elapsed.unwrap_or(0.0))
                    );
                    if flag_bench {
                        let done = state.done_elapsed.unwrap_or(0.0);
                        let avg_steps = if done > 0.0 {
                            run_steps_total as f64 / done
                        } else {
                            0.0
                        };
                        let avg_sticks = if done > 0.0 {
                            run_sticks_total as f64 / done
                        } else {
                            0.0
                        };
                        println!(
                            "[bench] total_steps={} total_sticks={} avg_steps/s={:.0} avg_sticks/s={:.0}",
                            run_steps_total, run_sticks_total, avg_steps, avg_sticks
                        );
                    }
                    state.paused_for_restart = true;
                    state.walker_is[wi] = None;
                    state.prev_is[wi] = -1;
                    state.walker_steps_arr[wi] = 0;
                    state.spawn_shells[wi] = None;
                    break;
                }

                state.walker_is[wi] = None;
                state.prev_is[wi] = -1;
                state.walker_steps_arr[wi] = 0;
                state.spawn_shells[wi] = None;
                continue;
            }

            let mut moved = false;
            for _ in 0..step_count {
                let step = &walk_step_choices[(xs64(&mut xs) & step_mask) as usize];
                let nx = x + step.0;
                let ny = y + step.1;
                if nx >= 0 && nx < w && ny >= 0 && ny < h {
                    let ni = (ny * w + nx) as usize;
                    if geom.in_circle[ni] != 0 {
                        state.prev_is[wi] = walker_i as isize;
                        state.walker_is[wi] = Some(ni);
                        state.walker_steps_arr[wi] += 1;
                        moved = true;
                        break;
                    }
                }
            }

            if !moved {
                state.walker_is[wi] = None;
                state.prev_is[wi] = -1;
                state.walker_steps_arr[wi] = 0;
                state.spawn_shells[wi] = None;
                continue;
            }

            if flag_max_walk_steps > 0 && state.walker_steps_arr[wi] >= flag_max_walk_steps {
                state.walker_is[wi] = None;
                state.prev_is[wi] = -1;
                state.walker_steps_arr[wi] = 0;
                state.spawn_shells[wi] = None;
            }
        }

        let now = get_time();
        if args.bench && now - bench_last_at >= args.bench_interval.max(0.1) {
            let window_dt = now - bench_last_at;
            let steps_per_sec = if window_dt > 0.0 {
                bench_window_steps as f64 / window_dt
            } else {
                0.0
            };
            let sticks_per_sec = if window_dt > 0.0 {
                bench_window_sticks as f64 / window_dt
            } else {
                0.0
            };
            println!(
                "[bench] t={} steps/s={:.0} sticks/s={:.0} total_steps={} total_sticks={}",
                format_duration(now - state.run_start_time),
                steps_per_sec,
                sticks_per_sec,
                run_steps_total,
                run_sticks_total
            );
            bench_window_steps = 0;
            bench_window_sticks = 0;
            bench_last_at = now;
        }
        let elapsed_now = state
            .done_elapsed
            .unwrap_or_else(|| now - state.run_start_time);
        let paused = state.paused_for_restart;
        let title_state = (
            paused,
            state.lit_count,
            get_fps(),
            elapsed_now as i64,
            state.batch_count,
        );
        if render_enabled && now >= next_title_at && title_state != last_title_state {
            update_title(
                get_fps(),
                state.lit_count,
                state.paused_for_restart,
                elapsed_now,
            );
            last_title_state = title_state;
            next_title_at = now + TITLE_UPDATE_INTERVAL;
        }
        sim_frames += 1;
        // Only flush the render target and swap buffers when the display content
        // actually changed (every render_every frames). The GL buffer swap
        // (next_frame) is the dominant per-frame cost even in render mode; calling
        // it every batch was the main bottleneck.
        let flush_rt = render_enabled && (paused || sim_frames % render_every as u64 == 0);
        if render_enabled {
            render_scene(
                &geom,
                &mut state,
                get_fps(),
                elapsed_now,
                paused,
                now < saved_notice_until,
                true,
                None,
                flush_rt,
            );
        }
        if flush_rt || (!render_enabled && now - last_event_poll >= 0.1) {
            last_event_poll = now;
            next_frame().await;
        }
    }
}
