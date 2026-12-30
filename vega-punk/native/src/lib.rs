//! Native boundary for Vega-punk. The Python controller owns the async event loop.
mod document;
mod editor;
mod find;
mod view;

use document::Document;
use editor::Editor;
use pyo3::prelude::*;
use ratatui::{
    Terminal,
    backend::{CrosstermBackend, TestBackend},
    crossterm::{
        cursor::Show,
        event::{
            self, DisableBracketedPaste, EnableBracketedPaste, Event, KeyCode, KeyEventKind,
            KeyModifiers,
        },
        execute,
        terminal::{self, EnterAlternateScreen, LeaveAlternateScreen},
    },
};
use std::{
    io::{self, IsTerminal, Stderr, stderr},
    time::Duration,
};
use view::View;

fn read_event() -> io::Result<Option<(String, String)>> {
    if !event::poll(Duration::ZERO)? {
        return Ok(None);
    }
    let key = match event::read()? {
        Event::Paste(data) => return Ok(Some(("paste".into(), data))),
        Event::Resize(..) => "resize".into(),
        Event::Key(k) if k.kind != KeyEventKind::Release => {
            let ctrl = k.modifiers.contains(KeyModifiers::CONTROL);
            let alt = k.modifiers.contains(KeyModifiers::ALT);
            let name = match k.code {
                KeyCode::Char(c) if !ctrl && !alt => {
                    return Ok(Some(("text".into(), c.to_string())));
                }
                KeyCode::Char(c) => c.to_ascii_lowercase().to_string(),
                KeyCode::Esc => "escape".into(),
                KeyCode::Enter => "enter".into(),
                KeyCode::BackTab => "backtab".into(),
                KeyCode::Tab => "tab".into(),
                KeyCode::Up => "up".into(),
                KeyCode::Down => "down".into(),
                KeyCode::Left => "left".into(),
                KeyCode::Right => "right".into(),
                KeyCode::Home => "home".into(),
                KeyCode::End => "end".into(),
                KeyCode::PageUp => "pageup".into(),
                KeyCode::PageDown => "pagedown".into(),
                KeyCode::Backspace => "backspace".into(),
                KeyCode::Delete => "delete".into(),
                KeyCode::F(1) => "f1".into(),
                _ => return Ok(None),
            };
            if ctrl {
                format!("ctrl+{name}")
            } else if alt {
                format!("alt+{name}")
            } else {
                name
            }
        }
        _ => return Ok(None),
    };
    Ok(Some((key, String::new())))
}

#[pyclass(module = "vega_punk._terminal")]
struct Screen {
    terminal: Option<Terminal<CrosstermBackend<Stderr>>>,
}

fn restore() {
    let _ = execute!(stderr(), DisableBracketedPaste, LeaveAlternateScreen, Show);
    let _ = terminal::disable_raw_mode();
}

impl Drop for Screen {
    fn drop(&mut self) {
        self.close();
    }
}

#[pymethods]
impl Screen {
    #[new]
    fn new() -> io::Result<Self> {
        if !io::stdin().is_terminal() || !stderr().is_terminal() {
            return Err(io::Error::other("The TUI requires an interactive terminal"));
        }
        terminal::enable_raw_mode()?;
        let result = execute!(stderr(), EnterAlternateScreen, EnableBracketedPaste)
            .and_then(|_| Terminal::new(CrosstermBackend::new(stderr())));
        if result.is_err() {
            restore();
        }
        Ok(Self {
            terminal: Some(result?),
        })
    }

    fn close(&mut self) {
        if self.terminal.take().is_some() {
            restore();
        }
    }

    fn poll(&self) -> io::Result<Option<(String, String)>> {
        read_event()
    }

    fn clear(&mut self) -> io::Result<()> {
        if let Some(t) = &mut self.terminal {
            t.clear()?;
        }
        Ok(())
    }

    fn draw(&mut self, state: View, editor: &mut Editor, body: &mut Document) -> io::Result<()> {
        if let Some(t) = &mut self.terminal {
            t.draw(|frame| view::draw(frame, state, editor, body))?;
        }
        Ok(())
    }
}

#[pyfunction]
fn preview(
    state: View,
    editor: &mut Editor,
    body: &mut Document,
    width: u16,
    height: u16,
) -> String {
    let mut t = Terminal::new(TestBackend::new(width, height)).unwrap();
    t.draw(|frame| view::draw(frame, state, editor, body))
        .unwrap();
    let mut out = String::new();
    for row in t.backend().buffer().content.chunks(width.max(1) as usize) {
        for c in row {
            out.push_str(c.symbol());
        }
        out.push('\n');
    }
    out
}

#[pymodule]
fn _terminal(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Screen>()?;
    m.add_class::<Editor>()?;
    m.add_class::<Document>()?;
    m.add_function(wrap_pyfunction!(preview, m)?)?;
    Ok(())
}
