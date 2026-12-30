use super::{Document, Editor};
use pyo3::prelude::*;
use ratatui::{
    Frame,
    layout::Rect,
    style::{Color, Stylize},
    text::{Line, Span},
    widgets::{Block, Clear},
};
use unicode_width::UnicodeWidthStr;

pub const BG: Color = Color::Rgb(17, 19, 24);
pub const PANEL: Color = Color::Rgb(31, 35, 43);
pub const SUBTLE: Color = Color::Rgb(66, 74, 89);
pub const INK: Color = Color::Rgb(235, 235, 232);
pub const MUTED: Color = Color::Rgb(155, 163, 179);
pub const MINT: Color = Color::Rgb(125, 224, 191);
pub const GOLD: Color = Color::Rgb(250, 193, 119);
pub const LILAC: Color = Color::Rgb(188, 166, 255);
pub const RED: Color = Color::Rgb(255, 139, 139);

#[derive(FromPyObject)]
pub struct View {
    title: String,
    workspace: String,
    policy: String,
    model: String,
    mode: String,
    status: String,
    usage: String,
    notice: String,
    placeholder: String,
    hints: String,
    detail: String,
    panel: String,
    items: Vec<(String, String)>,
    selected: usize,
    capacity: usize,
    editable: bool,
    busy: bool,
    tick: usize,
}

pub fn clean(text: &str) -> String {
    text.replace('\t', "    ")
        .chars()
        .filter(|c| !c.is_control())
        .collect()
}

fn row(r: Rect, i: u16) -> Rect {
    Rect::new(r.x, r.y + i, r.width, 1)
}

fn center(r: Rect, w: u16, h: u16) -> Rect {
    let (w, h) = (w.min(r.width), h.min(r.height));
    Rect::new(r.x + (r.width - w) / 2, r.y + (r.height - h) / 2, w, h)
}

fn inset(r: Rect, n: u16) -> Rect {
    Rect::new(r.x + n, r.y, r.width.saturating_sub(n * 2), r.height)
}

fn pair(f: &mut Frame, area: Rect, left: Line, right: Line) {
    let w = right.width().min(area.width as usize) as u16;
    let mut l = area;
    if w > 0 && w + 4 < area.width {
        l.width -= w + 1;
        f.render_widget(right, Rect::new(area.right() - w, area.y, w, 1));
    }
    f.render_widget(left, l);
}

fn hints(keys: &str, width: u16) -> Line<'static> {
    let mut spans = Vec::new();
    let mut free = width as usize;
    for hint in keys.split('|') {
        let needed = hint.width() + if spans.is_empty() { 0 } else { 3 };
        if needed > free {
            continue;
        }
        free -= needed;
        let (key, label) = hint.split_once(' ').unwrap_or((hint, ""));
        if !spans.is_empty() {
            spans.push(Span::raw("   "));
        }
        spans.push(clean(key).fg(INK));
        spans.push(format!(" {}", clean(label)).fg(MUTED));
    }
    Line::from(spans)
}

// Two square pixels per terminal cell. The apple sits in the parting.
fn professor(f: &mut Frame, r: Rect) {
    const FACE: [&str; 26] = [
        "...............b..lll............",
        "................blll.............",
        ".............rrr.rrr.............",
        "............rwwrrrrrd............",
        "............rwrrrrrrd............",
        ".......w....rrrrrrrdd....w.......",
        ".......www...rrrdrdd...www.......",
        "...ww..wwwwwwssssssswwwwww..ww...",
        "....wwwwwwwwwpppppppwwwwwwwww....",
        ".....wwwwssspppppppppssswwww.....",
        "..wwwwwwsspppppppppppppsswwwwww..",
        "...wwwwssppwwwwpppwwwwppsswwww...",
        "....wwwwppwwwwpppppwwwwppwwww....",
        "..wwwwwsppbbbbpppppbbbbppswwwww..",
        ".wwwwwsspbwwwwbpppbwwwwbpsswwwww.",
        ".....ssspbwbbwbpppbwbbwbpsss.....",
        "...wwspppbwbbwbpppbwbbwbpppsww...",
        "....wspopwbbbbppopwbbbbwpopsw....",
        ".....sppphhpppooooopphhpppss.....",
        "......sspppwwwwwwwwwwwpppss......",
        ".....ssspwwwwwwwwwwwwwwwpsss.....",
        "........wwwwssbbbbbsswwww........",
        ".......wwsspppbhhhbpppssww.......",
        "............ppphhhppp............",
        "..........wwwooooooowww..........",
        ".........wwwwpmmbmmpwwww.........",
    ];
    fn pixel(code: u8) -> Color {
        match code {
            b'w' => Color::Rgb(255, 250, 232),
            b's' => Color::Rgb(176, 193, 215),
            b'p' => Color::Rgb(255, 212, 163),
            b'o' => Color::Rgb(221, 143, 100),
            b'h' => Color::Rgb(250, 126, 123),
            b'b' => Color::Rgb(61, 44, 55),
            b'r' => Color::Rgb(255, 76, 73),
            b'd' => Color::Rgb(190, 43, 66),
            b'l' => Color::Rgb(153, 224, 100),
            b'm' => MINT,
            _ => BG,
        }
    }
    if std::env::var_os("NO_COLOR").is_some_and(|v| !v.is_empty()) {
        let ink = [
            "╲ ◢◤",
            "▄██▄██▄",
            "█▀█████",
            "▄    ▀█▄█▀    ▄",
            "╲▄▄  ▀███████████▀  ▄▄╱",
            "▀█████▀▀       ▀▀█████▀",
            "▄████▀ ▄███   ███▄ ▀████▄",
            "◢███▌ ╭───╮ ╭───╮ ▐███◣",
            "▀▀◤( │ ● ├─┤ ● │ )◥▀▀",
            "◢██◣ ╰───╯▲╰───╯ ◢██◣",
            "◥ ◢█████████████◣ ◤",
            "▀▀▀╲  ◡  ╱▀▀▀",
            "▄███◢◣███▄",
        ];
        for (i, line) in ink.into_iter().enumerate() {
            f.render_widget(Line::from(line).centered(), row(r, i as u16));
        }
        return;
    }
    for (i, pair) in FACE.as_chunks::<2>().0.iter().enumerate() {
        let pixels =
            pair[0]
                .bytes()
                .zip(pair[1].bytes())
                .map(|(top, bottom)| match (top, bottom) {
                    (b'.', b'.') => " ".fg(BG),
                    (b'.', _) => "▄".fg(pixel(bottom)),
                    _ if top == bottom => "█".fg(pixel(top)),
                    _ => "▀".fg(pixel(top)).bg(pixel(bottom)),
                });
        f.render_widget(Line::from_iter(pixels).centered(), row(r, i as u16));
    }
}

// The composer stays focused while the selection scrolls through matching commands.
fn command_menu(f: &mut Frame, area: Rect, v: &View) {
    let count = area.height as usize;
    let start = v
        .selected
        .saturating_sub(count / 2)
        .min(v.items.len().saturating_sub(count));
    f.render_widget(Clear, area);
    for (i, (name, description)) in v.items.iter().enumerate().skip(start).take(count) {
        let dest = row(area, (i - start) as u16);
        let active = i == v.selected;
        let (bg, ink, muted) = if active {
            (MINT, BG, BG)
        } else {
            (PANEL, INK, MUTED)
        };
        f.render_widget(Block::new().bg(bg), dest);
        let mut line = Line::from(vec![
            if active { " › " } else { "   " }.fg(ink),
            clean(name).fg(ink).bold(),
        ]);
        if line.width() + 6 < dest.width as usize {
            let gap = 24usize.saturating_sub(line.width()).clamp(2, 20);
            line.push_span(" ".repeat(gap));
            line.push_span(clean(description).fg(muted));
        }
        f.render_widget(line, dest);
    }
}

pub fn draw(f: &mut Frame, v: View, e: &mut Editor, doc: &mut Document) {
    let screen = f.area();
    f.render_widget(Block::new().bg(BG).fg(INK), screen);
    if screen.height < 9 || screen.width < 28 {
        f.render_widget("Resize terminal".fg(MUTED), screen);
        return;
    }
    let area = inset(screen, if screen.width >= 66 { 3 } else { 1 });
    pair(
        f,
        row(area, area.height - 1),
        Line::from(clean(&v.workspace).fg(MUTED)),
        Line::from(clean(&v.policy).fg(MUTED)),
    );
    let top = Rect {
        height: area.height - 2,
        ..area
    };
    if doc.find.is_some() {
        let lane = center(top, 116, top.height);
        let name = if v.panel.is_empty() {
            &v.title
        } else {
            &v.panel
        };
        f.render_widget(
            Line::from(vec!["✦  ".fg(MINT), clean(name).fg(INK).bold()]),
            row(lane, 0),
        );
        let body = Rect::new(lane.x, 2, lane.width, lane.height - 5);
        doc.render(f, body);
        if let Some(find) = &mut doc.find {
            find.bar(f, row(lane, lane.height - 2));
        }
        f.render_widget(
            hints(
                "Esc close|Enter next|↑ previous|PgUp/PgDn scroll",
                lane.width,
            ),
            row(lane, lane.height - 1),
        );
        return;
    }
    if !v.panel.is_empty() {
        dialog(f, top, &v, e, doc);
        return;
    }
    let home = doc.empty() && area.height >= 16;
    let lane = center(top, if home { 82 } else { 116 }, top.height);
    let accent = match v.mode.as_str() {
        "Plan" => LILAC,
        "Answer" | "Approval" => GOLD,
        _ => MINT,
    };
    let input = e.layout(lane.width.saturating_sub(6) as usize);
    let compact = top.height < 14;
    let max_rows = if compact { 1 } else { (top.height / 3).min(9) };
    let height = (input.lines.len().min(max_rows as usize) as u16).max(1);
    let panel_h = height + if compact { 1 } else { 4 };
    let room = top.height - panel_h - 1;
    let menu_h = (v.items.len().min(6) as u16).min(room.saturating_sub(1));
    let panel_y = if home && menu_h > 0 {
        (room + menu_h).div_ceil(2)
    } else if home {
        let free = top.height - panel_h - 1;
        let large = free >= 15 && lane.width >= 33;
        let art_h = if large { 13 } else { 3 };
        let y = (free + art_h + 2) / 2;
        let start = y - art_h - 2;
        if large {
            professor(f, Rect::new(lane.x, start, lane.width, art_h));
        } else {
            for (i, line) in ["🍎".fg(RED), "彡( •ᴗ• )ミ".fg(INK), "╰─ ʚɞ ─╯".fg(MINT)]
                .into_iter()
                .enumerate()
            {
                f.render_widget(Line::from(line).centered(), row(lane, start + i as u16));
            }
        }
        y
    } else {
        top.height - panel_h - 1
    };
    let panel = Rect::new(lane.x, panel_y, lane.width, panel_h);
    let mut scrolled = false;
    if !home {
        let first = if compact { 1 } else { 2 };
        let body = Rect::new(lane.x, first, lane.width, panel_y.saturating_sub(first + 1));
        scrolled = doc.render(f, body);
        let head = Line::from(vec!["✦  ".fg(MINT), clean(&v.title).fg(INK).bold()]);
        let mut status = vec![];
        if v.busy {
            let spinner = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];
            status.push(spinner[v.tick % spinner.len()].fg(GOLD));
        }
        status.push(format!(" {}", clean(&v.status)).fg(if v.busy { GOLD } else { MUTED }));
        if lane.width >= 55 && !v.usage.is_empty() {
            status.push(format!("  ·  {}", clean(&v.usage)).fg(MUTED));
        }
        pair(f, row(lane, 0), head, Line::from(status));
    }
    let detail = if !v.notice.is_empty() {
        clean(&v.notice).fg(GOLD)
    } else {
        clean(&v.detail).fg(if v.detail.starts_with("›") {
            MINT
        } else {
            MUTED
        })
    };
    if menu_h > 0 {
        command_menu(
            f,
            Rect::new(lane.x, panel_y - menu_h, lane.width, menu_h),
            &v,
        );
    } else if panel_y > 0 {
        let tail = if scrolled {
            "↓  Ctrl+End  latest"
        } else {
            ""
        };
        pair(
            f,
            row(lane, panel_y - 1),
            Line::from(detail),
            Line::from(tail.fg(MINT)),
        );
    }
    f.render_widget(Block::new().bg(PANEL), panel);
    for strip in panel.rows() {
        f.render_widget("▌".fg(accent), strip);
    }
    let y = panel_y + u16::from(!compact);
    let x = panel.x + 4;
    let start = (input.row + 1).saturating_sub(height as usize);
    f.render_widget("›".fg(accent).bold(), Rect::new(panel.x + 2, y, 1, 1));
    for (i, line) in input
        .lines
        .iter()
        .skip(start)
        .take(height as usize)
        .enumerate()
    {
        let dest = Rect::new(x, y + i as u16, panel.width - 5, 1);
        if input.lines.len() == 1 && line.is_empty() {
            let text = match v.mode.as_str() {
                "Build" if dest.width < 36 => "Ask anything…",
                "Steer" if dest.width < 37 => "Guide this run…",
                "Plan" if dest.width < 25 => "Plan a task…",
                "Approval" if dest.width < 25 && v.placeholder.starts_with('●') => {
                    "● Deny  ○ Allow once"
                }
                "Approval" if dest.width < 25 => "○ Deny  ● Allow once",
                _ => &v.placeholder,
            };
            f.render_widget(clean(text).fg(if v.editable { MUTED } else { GOLD }), dest);
        } else {
            f.render_widget((*line).fg(INK), dest);
        }
    }
    if v.editable {
        f.set_cursor_position((x + input.column as u16, y + (input.row - start) as u16));
    }
    let action = match v.mode.as_str() {
        _ if menu_h > 0 => "Enter  select",
        "Approval" => "Enter  decide",
        "Answer" => "Ctrl+S  answer",
        "Steer" => "Ctrl+S  steer",
        _ => "Ctrl+S  send",
    };
    let bar = inset(row(panel, panel_h - 1 - u16::from(!compact)), 2);
    let available = (bar.width as usize).saturating_sub(v.mode.width() + action.width() + 5);
    let mut model = clean(&v.model);
    if model.width() > available {
        if model.starts_with("Choose model") {
            model = "Alt+M".to_string();
        } else {
            while let Some((shorter, _)) = model.rsplit_once("  ·  ") {
                model.truncate(shorter.len());
                if model.width() <= available {
                    break;
                }
            }
        }
        if model.width() > available {
            while !model.is_empty() && model.width() >= available {
                model.pop();
            }
            if available > 1 {
                model.push('…');
            }
        }
    }
    let meta = Line::from(vec![
        clean(&v.mode).fg(accent).bold(),
        "   ".into(),
        model.fg(MUTED),
    ]);
    pair(f, bar, meta, Line::from(action.fg(INK)));
    f.render_widget(hints(&v.hints, lane.width), row(lane, panel_y + panel_h));
}

fn dialog(f: &mut Frame, r: Rect, v: &View, e: &mut Editor, doc: &mut Document) {
    let reading = !doc.empty();
    let count = v.items.len().min(11) as u16;
    let area = if reading {
        center(r, 112, r.height)
    } else {
        center(r, 74, 7 + v.capacity.min(11) as u16)
    };
    let mut inside = inset(area, 2);
    if !reading && area.height > 9 {
        inside.y += 1;
        inside.height -= 2;
    }
    f.render_widget(Block::new().bg(PANEL), area);
    let mut heading = Line::from(vec!["✦  ".fg(MINT), clean(&v.panel).fg(INK).bold()]);
    if !reading && v.capacity > 0 && inside.width as usize > heading.width() + 24 {
        heading.push_span(
            format!(
                "   {} / {}",
                if v.items.is_empty() {
                    0
                } else {
                    v.selected + 1
                },
                v.items.len()
            )
            .fg(MUTED),
        );
    }
    pair(
        f,
        row(inside, 0),
        heading,
        Line::from("Esc  back".fg(MUTED)),
    );
    let mut first = 1;
    if v.editable {
        let input = e.layout(inside.width.saturating_sub(3) as usize);
        let field = row(inside, first);
        f.render_widget(Block::new().bg(BG), field);
        f.render_widget("› ".fg(MINT), field);
        let dest = Rect::new(inside.x + 2, field.y, inside.width - 2, 1);
        if input.lines.len() == 1 && input.lines[0].is_empty() {
            f.render_widget(clean(&v.placeholder).fg(MUTED), dest);
        } else {
            f.render_widget(input.lines[input.row].fg(INK), dest);
        }
        f.set_cursor_position((dest.x + input.column as u16, dest.y));
        first += 1;
    }
    let last = inside.height - 1;
    f.render_widget(hints(&v.hints, inside.width), row(inside, last));
    let info = if v.notice.is_empty() {
        &v.detail
    } else {
        &v.notice
    };
    let mut end = last;
    if !info.is_empty() && last > first {
        end -= 1;
        f.render_widget(clean(info).fg(GOLD), row(inside, end));
    }
    let space = end.saturating_sub(first);
    let rows = count.min(if reading { space / 2 } else { space });
    if reading {
        doc.render(
            f,
            Rect::new(inside.x, inside.y + first, inside.width, space - rows),
        );
        first = end - rows;
    } else if space > rows {
        first += 1;
    }
    let start = (v.selected + 1).saturating_sub(rows as usize);
    for (i, (name, key)) in v.items.iter().enumerate().skip(start).take(rows as usize) {
        let rect = row(inside, first + (i - start) as u16);
        let active = i == v.selected;
        let (fg, sub) = if active {
            f.render_widget(Block::new().bg(MINT), rect);
            (BG, BG)
        } else {
            (INK, MUTED)
        };
        let label = Line::from(vec![
            if active { " › " } else { "   " }.fg(fg),
            clean(name).fg(fg),
        ]);
        pair(
            f,
            rect,
            label,
            Line::from(format!("{} ", clean(key)).fg(sub)),
        );
    }
}
