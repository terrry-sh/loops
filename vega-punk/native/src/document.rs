//! Wrap transcript blocks once per update or resize. Keep a reader's position
//! while new tokens arrive, and follow the tail only if already at the bottom.
use super::{find::Find, view::*};
use pyo3::prelude::*;
use ratatui::{
    Frame,
    layout::Rect,
    style::{Color, Style},
    text::{Line, Span},
};
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

#[pyclass(module = "vega_punk._terminal")]
#[derive(Default)]
pub struct Document {
    blocks: Vec<(String, String)>,
    lines: Vec<Line<'static>>,
    ends: Vec<usize>,
    starts: Vec<usize>,
    pub find: Option<Find>,
    width: u16,
    page: usize,
    offset: Option<usize>,
}

#[pymethods]
impl Document {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn update(&mut self, blocks: Vec<(String, String)>, reset: bool) {
        // Only reflow the changed suffix of a streaming conversation.
        let keep = self
            .blocks
            .iter()
            .zip(&blocks)
            .take(self.ends.len())
            .take_while(|(a, b)| a == b)
            .count();
        self.ends.truncate(keep);
        self.lines.truncate(self.ends.last().copied().unwrap_or(0));
        self.starts.truncate(
            self.starts
                .partition_point(|&start| start < self.lines.len()),
        );
        self.blocks = blocks;
        if let Some(find) = &mut self.find {
            find.dirty = true;
        }
        if reset {
            self.offset = None;
        }
    }

    fn search_key(&mut self, key: &str, data: &str) -> bool {
        if self.find.is_some() && matches!(key, "escape" | "ctrl+f") {
            self.find = None;
        } else if key == "ctrl+f" {
            self.find = Some(Find::default());
        } else if let Some(find) = &mut self.find {
            find.key(key, data);
        } else {
            return false;
        }
        true
    }

    fn scroll(&mut self, key: &str) {
        let last = self.lines.len().saturating_sub(self.page);
        let pos = self.offset.unwrap_or(last);
        let step = self.page.saturating_sub(2).max(1);
        self.offset = match key {
            "pageup" => Some(pos.saturating_sub(step)),
            "pagedown" => (pos + step < last).then_some(pos + step),
            "ctrl+home" => Some(0),
            "ctrl+end" => None,
            _ => self.offset,
        };
    }
}

impl Document {
    pub fn empty(&self) -> bool {
        self.blocks.is_empty()
    }

    pub fn render(&mut self, f: &mut Frame, area: Rect) -> bool {
        if area.is_empty() {
            return false;
        }
        if area.width != self.width {
            self.lines.clear();
            self.ends.clear();
            self.starts.clear();
            if let Some(find) = &mut self.find {
                find.dirty = true;
                find.jump = true;
            }
            self.width = area.width;
        }
        for (kind, text) in &self.blocks[self.ends.len()..] {
            block(
                &mut self.lines,
                &mut self.starts,
                area.width as usize,
                kind,
                text,
            );
            self.ends.push(self.lines.len());
        }
        self.page = area.height as usize;
        let last = self.lines.len().saturating_sub(self.page);
        if let Some(find) = &mut self.find {
            if find.dirty {
                find.index(&self.lines, &self.starts);
            }
            if let Some(row) = find.target() {
                self.offset = Some(row.saturating_sub(self.page / 2));
            }
        }
        let start = self.offset.unwrap_or(last).min(last);
        self.offset = (start < last).then_some(start);
        for (row, line) in area.rows().zip(&self.lines[start..]) {
            f.render_widget(line, row);
        }
        if let Some(find) = &self.find {
            find.highlight(f, area, start);
        }
        if last > 0 && area.right() < f.area().right() {
            let height = area.height as usize;
            let thumb = (height * height / self.lines.len()).max(1);
            let y = start * (height - thumb) / last;
            for i in 0..height {
                let color = if (y..y + thumb).contains(&i) {
                    MUTED
                } else {
                    SUBTLE
                };
                f.render_widget(
                    ratatui::text::Span::styled("▕", Style::new().fg(color)),
                    Rect::new(area.right(), area.y + i as u16, 1, 1),
                );
            }
        }
        self.offset.is_some()
    }
}

fn inline(mut s: &str, normal: Style) -> Vec<(&str, Style)> {
    let mut spans = Vec::new();
    while let Some(i) = s.find(['*', '`']) {
        let (mark, style) = if s[i..].starts_with("**") {
            ("**", normal.bold())
        } else if s[i..].starts_with('`') {
            ("`", normal.fg(MINT).bg(PANEL))
        } else {
            spans.push((&s[..i + 1], normal));
            s = &s[i + 1..];
            continue;
        };
        let rest = &s[i + mark.len()..];
        let Some(j) = rest.find(mark) else {
            break;
        };
        spans.push((&s[..i], normal));
        spans.push((&rest[..j], style));
        s = &rest[j + mark.len()..];
    }
    spans.push((s, normal));
    spans
}

fn block(
    out: &mut Vec<Line<'static>>,
    starts: &mut Vec<usize>,
    width: usize,
    kind: &str,
    text: &str,
) {
    let (rail, fg, bg) = match kind {
        "user" => (MINT, INK, PANEL),
        "title" | "ok" => (BG, MINT, BG),
        "warn" | "tool" => (BG, GOLD, BG),
        "error" => (BG, RED, BG),
        "output" => (SUBTLE, MUTED, BG),
        "muted" => (BG, MUTED, BG),
        "question" => (GOLD, INK, PANEL),
        _ => (BG, INK, BG),
    };
    let mut code = false;
    for raw in text.split('\n') {
        let mut s = raw;
        let mut style = Style::new().fg(fg).bg(bg);
        let mut stripe = rail;
        if matches!(kind, "title" | "warn" | "ok" | "error" | "tool") {
            style = style.bold();
        }
        if kind == "markdown" {
            if let Some(lang) = s.trim_start().strip_prefix("```") {
                code = !code;
                if lang.is_empty() {
                    continue;
                }
                s = lang;
                style = style.fg(MUTED);
            } else if code {
                style = style.fg(LILAC).bg(PANEL);
                stripe = SUBTLE;
            } else if s.starts_with('#')
                && let Some(h) = s.trim_start_matches('#').strip_prefix(' ')
            {
                s = h;
                style = style.fg(MINT).bold();
            }
        }
        if kind == "diff" || (code && kind == "markdown") {
            style = match s.chars().next() {
                Some('+') => style.fg(MINT),
                Some('-') => style.fg(RED),
                Some('@') => style.fg(LILAC),
                _ => style,
            }
        }
        let clean = clean(s);
        let parts = if kind == "markdown" && !code {
            inline(&clean, style)
        } else {
            vec![(clean.as_str(), style)]
        };
        starts.push(out.len());
        wrap(out, width, stripe, style, parts);
    }
}

// Keep indentation and hard breaks in tool output, including words longer than
// the viewport. Ratatui receives only visible rows even for very large runs.
fn wrap(
    out: &mut Vec<Line<'static>>,
    width: usize,
    stripe: Color,
    style: Style,
    parts: Vec<(&str, Style)>,
) {
    let capacity = width.saturating_sub(2).max(1);
    let fresh = || {
        Line::from(Span::styled(
            if stripe == BG { "  " } else { "▌ " },
            Style::new().fg(stripe),
        ))
        .style(style)
    };
    let mut line = fresh();
    let mut x = 0;
    for (text, attr) in parts {
        let mut chunk = String::new();
        for word in text.split_word_bounds() {
            let w = word.width();
            if x > 0 && x + w > capacity && w <= capacity && !word.trim().is_empty() {
                line.push_span(Span::styled(std::mem::take(&mut chunk), attr));
                out.push(line);
                line = fresh();
                x = 0;
            }
            for g in word.graphemes(true) {
                if x > 0 && x + g.width() > capacity {
                    line.push_span(Span::styled(std::mem::take(&mut chunk), attr));
                    out.push(line);
                    line = fresh();
                    x = 0;
                }
                chunk.push_str(g);
                x += g.width();
            }
        }
        line.push_span(Span::styled(chunk, attr));
    }
    out.push(line);
}
