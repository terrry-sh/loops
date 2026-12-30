//! Search visible text across Markdown spans and soft wraps. Only build the
//! match index while the user has a search open.
use crate::{editor::Editor, view::*};
use ratatui::{
    Frame,
    layout::Rect,
    style::{Style, Stylize},
    text::Line,
    widgets::Block,
};
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

struct Highlight {
    row: usize,
    column: u16,
    width: u16,
    index: usize,
}

#[derive(Default)]
pub struct Find {
    editor: Editor,
    highlights: Vec<Highlight>,
    hits: Vec<usize>,
    selected: usize,
    pub dirty: bool,
    pub jump: bool,
}

impl Find {
    pub fn key(&mut self, key: &str, data: &str) {
        match key {
            "enter" | "down" | "tab" | "up" | "backtab" => {
                let count = self.hits.len();
                if count > 0 {
                    let step = if matches!(key, "up" | "backtab") {
                        count - 1
                    } else {
                        1
                    };
                    self.selected = (self.selected + step) % count;
                    self.jump = true;
                }
            }
            _ => {
                let before = self.editor.text.clone();
                self.editor.edit(key, &data.replace(['\n', '\r'], " "));
                if before != self.editor.text {
                    self.selected = 0;
                    self.dirty = true;
                    self.jump = true;
                }
            }
        }
    }

    pub fn index(&mut self, lines: &[Line], starts: &[usize]) {
        self.dirty = false;
        self.hits.clear();
        self.highlights.clear();
        let query = self.editor.text.to_lowercase();
        if query.is_empty() {
            return;
        }
        let mut text = String::new();
        for (i, &first) in starts.iter().enumerate() {
            let end = starts.get(i + 1).copied().unwrap_or(lines.len());
            let rows = &lines[first..end];
            text.clear();
            for line in rows {
                for span in line.spans.iter().skip(1) {
                    text.extend(span.content.chars().flat_map(char::to_lowercase));
                }
            }
            let mut matches = text.match_indices(&query).peekable();
            if matches.peek().is_none() {
                continue;
            }
            // Match offsets are bytes in folded text, terminal positions are cells.
            let mut byte = 0;
            let mut index = self.hits.len();
            'rows: for (j, line) in rows.iter().enumerate() {
                let mut column = 2;
                for span in line.spans.iter().skip(1) {
                    for g in span.content.graphemes(true) {
                        let Some(&(start, _)) = matches.peek() else {
                            break 'rows;
                        };
                        let next = byte
                            + g.chars()
                                .flat_map(char::to_lowercase)
                                .map(char::len_utf8)
                                .sum::<usize>();
                        let width = g.width() as u16;
                        if next > start {
                            if self.hits.len() == index {
                                self.hits.push(first + j);
                            }
                            if let Some(last) = self.highlights.last_mut()
                                && last.index == index
                                && last.row == first + j
                            {
                                last.width += width;
                            } else {
                                self.highlights.push(Highlight {
                                    row: first + j,
                                    column,
                                    width,
                                    index,
                                });
                            }
                            if next >= start + query.len() {
                                matches.next();
                                index += 1;
                            }
                        }
                        column += width;
                        byte = next;
                    }
                }
            }
        }
        self.selected = self.selected.min(self.hits.len().saturating_sub(1));
    }

    pub fn target(&mut self) -> Option<usize> {
        if !self.jump {
            return None;
        }
        self.jump = false;
        self.hits.get(self.selected).copied()
    }

    pub fn highlight(&self, f: &mut Frame, area: Rect, top: usize) {
        let start = self.highlights.partition_point(|hit| hit.row < top);
        for hit in &self.highlights[start..] {
            if hit.row >= top + area.height as usize {
                break;
            }
            let rect = Rect::new(
                area.x + hit.column,
                area.y + (hit.row - top) as u16,
                hit.width,
                1,
            );
            let color = if hit.index == self.selected {
                GOLD
            } else {
                MINT
            };
            f.buffer_mut()
                .set_style(rect, Style::new().bg(color).fg(BG).bold());
        }
    }

    pub fn bar(&mut self, f: &mut Frame, area: Rect) {
        let count = if self.editor.text.is_empty() {
            String::new()
        } else if self.hits.is_empty() {
            "No matches".into()
        } else {
            format!("{} / {}", self.selected + 1, self.hits.len())
        };
        let suffix = format!("{count} ");
        let width = area.width.saturating_sub(suffix.width() as u16 + 8);
        let rows = self.editor.layout(width as usize);
        f.render_widget(Block::new().bg(PANEL), area);
        f.render_widget(" Find ".fg(MINT).bold(), area);
        f.render_widget(
            rows.lines[rows.row].fg(INK),
            Rect::new(area.x + 6, area.y, width + 1, 1),
        );
        f.render_widget(Line::from(suffix.fg(GOLD)).right_aligned(), area);
        f.set_cursor_position((area.x + 6 + rows.column as u16, area.y));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn matches_inline_spans_soft_wraps_and_wide_cells() {
        let lines = [
            Line::from(vec!["  ".into(), "界 ".into(), "Ab".into()]),
            Line::from(vec!["  ".into(), "c abc".into()]),
            Line::from(vec!["  ".into(), "abc".into()]),
        ];
        let mut find = Find::default();
        find.key("paste", "ABC");
        find.index(&lines, &[0, 2]);
        assert_eq!(find.hits, [0, 1, 2]);
        assert_eq!(find.highlights[0].column, 5);
        assert_eq!(find.highlights[1].index, 0);
        find.key("up", "");
        assert_eq!(find.target(), Some(2));
        find.key("enter", "");
        assert_eq!(find.target(), Some(0));
        find.key("ctrl+u", "");
        find.key("paste", "ca");
        find.index(&lines, &[0, 2]);
        assert!(find.hits.is_empty());
    }
}
