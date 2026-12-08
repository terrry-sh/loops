use pyo3::exceptions::{PyLookupError, PyRuntimeError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::iterator::PySendResult;
use pyo3::types::{PyDict, PyIterator, PyList};
use pyo3::{PyTraverseError, PyVisit};

#[pyclass(subclass, module = "eppect._native")]
struct Node {
    op: u8,
    arg: Option<Py<PyAny>>,
    aux: Option<Py<PyAny>>,
    extra: Option<Py<PyAny>>,
}
#[pymethods]
impl Node {
    fn known(&self, py: Python<'_>) -> Option<(u8, Py<PyAny>)> {
        let channel = match self.op {
            0 => 0,
            4 => 1,
            10 => 2,
            18 => 6,
            _ => return None,
        };
        self.arg.as_ref().map(|arg| (channel, arg.clone_ref(py)))
    }
    #[new]
    #[pyo3(signature = (op, arg, aux=None, extra=None))]
    fn new(op: u8, arg: Py<PyAny>, aux: Option<Py<PyAny>>, extra: Option<Py<PyAny>>) -> Self {
        Self {
            op,
            arg: Some(arg),
            aux,
            extra,
        }
    }
    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        visit.call(&self.arg)?;
        visit.call(&self.aux)?;
        visit.call(&self.extra)
    }
    fn __clear__(&mut self) {
        self.arg = None;
        self.aux = None;
        self.extra = None;
    }
}

struct Release {
    f: Py<PyAny>,
    value: Py<PyAny>,
    env: Py<PyDict>,
}
impl Release {
    fn visit(&self, visit: &PyVisit<'_>) -> Result<(), PyTraverseError> {
        visit.call(&self.f)?;
        visit.call(&self.value)?;
        visit.call(&self.env)
    }
}
#[pyclass(module = "eppect._native")]
struct ScopeState {
    releases: Vec<Release>,
    closed: bool,
    closing_exit: Option<Py<PyAny>>,
}
#[pymethods]
impl ScopeState {
    #[new]
    fn new() -> Self {
        Self {
            releases: Vec::new(),
            closed: false,
            closing_exit: None,
        }
    }
    #[getter]
    fn closed(&self) -> bool {
        self.closed
    }
    #[getter]
    fn closing_exit(&self, py: Python<'_>) -> Py<PyAny> {
        self.closing_exit
            .as_ref()
            .map(|exit| exit.clone_ref(py))
            .unwrap_or_else(|| py.None())
    }
    fn add(&mut self, f: Py<PyAny>, value: Py<PyAny>, services: Py<PyDict>) -> bool {
        if self.closed {
            return false;
        }
        self.releases.push(Release {
            f,
            value,
            env: services,
        });
        true
    }
    #[getter]
    fn finalizer_count(&self) -> usize {
        self.releases.len()
    }
    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        visit.call(&self.closing_exit)?;
        for release in &self.releases {
            release.visit(&visit)?;
        }
        Ok(())
    }
    fn __clear__(&mut self) {
        self.releases.clear();
        self.closing_exit = None;
        self.closed = true;
    }
}
struct Outcome {
    channel: u8,
    value: Py<PyAny>,
}
struct CloseChain {
    remaining: Vec<Release>,
    outcome: Outcome,
    exit: Py<PyAny>,
    restore_scope: Option<Py<ScopeState>>,
    restore_env: Py<PyDict>,
}
enum Frame {
    Map(Py<PyAny>),
    Bind(Py<PyAny>),
    Catch(Py<PyAny>),
    CatchCause(Py<PyAny>),
    MapError(Py<PyAny>),
    Exit,
    Mask(usize),
    ScopeRestore(Option<Py<ScopeState>>),
    Restore(Py<PyAny>, Option<Py<PyAny>>),
    Then(Py<PyAny>),
    As(Py<PyAny>),
    Finalize(Py<PyAny>),
    Callback(Py<PyAny>),
    AfterFinalizer(Outcome),
    Register(Py<PyAny>),
    Scoped(Py<ScopeState>, Option<Py<ScopeState>>),
    ScopeResume(CloseChain),
    Each(Py<PyIterator>, Py<PyAny>, Py<PyList>),
    Work(usize, Py<PyIterator>, Py<PyAny>, Py<PyList>),
    Generator(Py<PyIterator>, Py<PyAny>),
}
#[pyclass(module = "eppect._native")]
struct Machine {
    current: Option<Py<PyAny>>,
    frames: Vec<Frame>,
    env: Option<Py<PyDict>>,
    value: Option<Py<PyAny>>,
    channel: u8,
    pending: bool,
    pending_next: Option<Py<PyAny>>,
    done: bool,
    scope: Option<Py<ScopeState>>,
    exit_factory: Option<Py<PyAny>>,
    combine_factory: Option<Py<PyAny>>,
    recover_factory: Option<Py<PyAny>>,
    mask: usize,
    interrupt_pending: bool,
    interrupted: bool,
    transitions: u64,
    atomic_success: bool,
}
impl Machine {
    fn next_work(
        &mut self,
        py: Python<'_>,
        iterator: Py<PyIterator>,
        f: Py<PyAny>,
        result: Py<PyList>,
    ) {
        match iterator.bind(py).clone().next() {
            Some(Ok(pair)) => match pair.extract::<(usize, Py<PyAny>)>() {
                Ok((index, value)) => {
                    match f.call1(py, (value,)) {
                        Ok(next) => {
                            self.current = Some(next);
                            self.channel = 0;
                        }
                        Err(error) => self.defect(py, error),
                    }
                    self.frames.push(Frame::Work(index, iterator, f, result));
                }
                Err(error) => self.defect(py, error),
            },
            Some(Err(error)) => self.defect(py, error),
            None => {
                self.value = Some(py.None());
                self.channel = 0;
            }
        }
    }
    fn close_generator(&mut self, py: Python<'_>, iterator: Py<PyIterator>) -> PyResult<()> {
        // Closing is synchronous. Retain the original outcome if close fails,
        // using exactly the same cause combination as effect finalization.
        if let Err(error) = iterator.call_method0(py, "close") {
            let previous = self.take_outcome(py);
            let close = Outcome {
                channel: 2,
                value: error.into_value(py).into_any(),
            };
            let outcome = self.merge(py, previous, close)?;
            self.set_outcome(outcome);
        }
        Ok(())
    }
    fn step_generator(
        &mut self,
        py: Python<'_>,
        iterator: Py<PyIterator>,
        effect_type: Py<PyAny>,
        remaining: &mut usize,
        env: &Bound<'_, PyDict>,
    ) -> PyResult<()> {
        self.atomic_success = false;
        let mut value = self.value.take().unwrap_or_else(|| py.None());
        loop {
            match iterator.bind(py).send(value.bind(py)) {
                Ok(PySendResult::Next(effect)) => {
                    let valid = if effect.is_exact_instance(effect_type.bind(py)) {
                        Ok(true)
                    } else {
                        effect.is_instance(effect_type.bind(py))
                    };
                    match valid {
                        Ok(true) => {
                            self.channel = 0;
                            // A queue operation may commit synchronously. Keep
                            // its first generator observer in this Rust call,
                            // including when that commit exhausts the budget.
                            let leaf =
                                effect.extract::<PyRef<'_, Node>>().ok().and_then(
                                    |node| match node.op {
                                        0 | 1 | 6 | 30 => node
                                            .arg
                                            .as_ref()
                                            .map(|arg| (node.op, arg.clone_ref(py))),
                                        _ => None,
                                    },
                                );
                            if let Some((30, take)) = leaf.as_ref().filter(|_| *remaining > 0) {
                                *remaining -= 1;
                                self.transitions += 1;
                                match take.call0(py) {
                                    Ok(next) => {
                                        let settled = next
                                            .bind(py)
                                            .extract::<PyRef<'_, Node>>()
                                            .ok()
                                            .and_then(|node| node.known(py));
                                        if let Some((0, result)) = settled {
                                            *remaining = remaining.saturating_sub(1);
                                            self.transitions += 1;
                                            value = result;
                                            continue;
                                        }
                                        self.current = Some(next);
                                    }
                                    Err(error) => self.defect(py, error),
                                }
                                self.frames.push(Frame::Generator(iterator, effect_type));
                                return Ok(());
                            }
                            let immediate = match leaf {
                                Some((0, value)) => Some(Ok(value)),
                                Some((op, arg)) if *remaining > 0 && op != 30 => {
                                    // Nonconstant instructions retain their own
                                    // transition as well as the generator send.
                                    *remaining -= 1;
                                    self.transitions += 1;
                                    Some(if op == 1 {
                                        arg.call0(py)
                                    } else {
                                        env.get_item(arg.bind(py)).and_then(|value| match value {
                                            Some(value) => Ok(value.unbind()),
                                            None => match arg.bind(py).getattr("default") {
                                                Ok(default) => default.call0().map(Bound::unbind),
                                                Err(_) => Err(PyLookupError::new_err(
                                                    "service not provided",
                                                )),
                                            },
                                        })
                                    })
                                }
                                _ => None,
                            };
                            let immediate = match immediate {
                                Some(Ok(value)) => Some(value),
                                Some(Err(error)) => {
                                    self.defect(py, error);
                                    self.frames.push(Frame::Generator(iterator, effect_type));
                                    return Ok(());
                                }
                                None => None,
                            };
                            if let Some(next) = immediate {
                                // Retain the generator locally through primitive
                                // successes, charging every send to the shared
                                // operation budget and preserving interrupt checks.
                                if *remaining > 0 && !(self.interrupt_pending && self.mask == 0) {
                                    *remaining -= 1;
                                    self.transitions += 1;
                                    value = next;
                                    continue;
                                }
                                self.value = Some(next);
                            } else {
                                self.current = Some(effect.unbind());
                            }
                        }
                        Ok(false) => self.defect(
                            py,
                            PyTypeError::new_err(
                                "generators must yield effects; use yield from effect",
                            ),
                        ),
                        Err(error) => self.defect(py, error),
                    }
                    // Keep ownership through arbitrary yielded effects, invalid
                    // yields, defects, interruption, and budget suspension.
                    self.frames.push(Frame::Generator(iterator, effect_type));
                }
                Ok(PySendResult::Return(value)) => {
                    self.channel = 0;
                    self.value = Some(value.unbind());
                    self.close_generator(py, iterator)?;
                }
                Err(error) => {
                    self.defect(py, error);
                    self.close_generator(py, iterator)?;
                }
            }
            return Ok(());
        }
    }
    fn defect(&mut self, py: Python<'_>, error: PyErr) {
        self.channel = 2;
        self.value = Some(error.into_value(py).into_any());
        self.current = None;
    }
    fn take_outcome(&mut self, py: Python<'_>) -> Outcome {
        Outcome {
            channel: self.channel,
            value: self.value.take().unwrap_or_else(|| py.None()),
        }
    }
    fn set_outcome(&mut self, outcome: Outcome) {
        self.channel = outcome.channel;
        self.value = Some(outcome.value);
        self.current = None;
    }
    fn merge(&self, py: Python<'_>, first: Outcome, second: Outcome) -> PyResult<Outcome> {
        if second.channel == 0 {
            return Ok(first);
        }
        if first.channel == 0 {
            return Ok(second);
        }
        let factory = self
            .combine_factory
            .as_ref()
            .ok_or_else(|| PyRuntimeError::new_err("missing cause factory"))?;
        let value = factory.call1(
            py,
            (first.channel, first.value, second.channel, second.value),
        )?;
        Ok(Outcome { channel: 6, value })
    }
    fn exit(&self, py: Python<'_>, outcome: &Outcome) -> PyResult<Py<PyAny>> {
        self.exit_factory
            .as_ref()
            .ok_or_else(|| PyRuntimeError::new_err("missing exit factory"))?
            .call1(py, (outcome.channel, outcome.value.clone_ref(py)))
    }
    fn callback(&mut self, py: Python<'_>, f: Py<PyAny>, bind: bool) {
        self.atomic_success = false;
        let value = self.value.take().unwrap_or_else(|| py.None());
        match f.call1(py, (value,)) {
            Ok(value) => {
                self.channel = 0;
                if bind {
                    self.current = Some(value);
                } else {
                    self.value = Some(value);
                }
            }
            Err(error) => self.defect(py, error),
        }
    }
    fn next_release(
        &mut self,
        py: Python<'_>,
        mut chain: CloseChain,
        env: &Bound<'_, PyDict>,
    ) -> PyResult<()> {
        if let Some(release) = chain.remaining.pop() {
            env.clear();
            env.update(release.env.bind(py).as_mapping())?;
            let exit = chain.exit.clone_ref(py);
            self.frames.push(Frame::ScopeResume(chain));
            match release.f.call1(py, (release.value, exit)) {
                Ok(node) => {
                    self.current = Some(node);
                    self.channel = 0;
                    self.value = None;
                }
                Err(error) => self.defect(py, error),
            }
        } else {
            env.clear();
            env.update(chain.restore_env.bind(py).as_mapping())?;
            self.scope = chain.restore_scope;
            self.mask -= 1;
            self.set_outcome(chain.outcome);
        }
        Ok(())
    }
    fn close_scope(
        &mut self,
        py: Python<'_>,
        scope: Py<ScopeState>,
        old_scope: Option<Py<ScopeState>>,
        outcome: Outcome,
        exit: Py<PyAny>,
        env: &Bound<'_, PyDict>,
    ) -> PyResult<()> {
        let remaining = {
            let mut state = scope.borrow_mut(py);
            if state.closed {
                Vec::new()
            } else {
                state.closed = true;
                state.closing_exit = Some(exit.clone_ref(py));
                std::mem::take(&mut state.releases)
            }
        };
        self.scope = Some(scope);
        self.mask += 1;
        self.next_release(
            py,
            CloseChain {
                remaining,
                outcome,
                exit,
                restore_scope: old_scope,
                restore_env: env.copy()?.unbind(),
            },
            env,
        )
    }
    fn next_item(
        &mut self,
        py: Python<'_>,
        iterator: Py<PyIterator>,
        f: Py<PyAny>,
        result: Py<PyList>,
    ) {
        let next = iterator.bind(py).clone().next();
        match next {
            Some(Ok(item)) => {
                let effect = f.call1(py, (item,));
                self.frames.push(Frame::Each(iterator, f, result));
                match effect {
                    Ok(node) => {
                        self.current = Some(node);
                        self.channel = 0;
                        self.value = None;
                    }
                    Err(error) => self.defect(py, error),
                }
            }
            Some(Err(error)) => self.defect(py, error),
            None => {
                self.channel = 0;
                self.value = Some(result.into_any());
            }
        }
    }
}
#[pymethods]
impl Machine {
    #[new]
    #[pyo3(signature = (effect, exit_factory=None, combine_factory=None, scope=None, services=None, recover_factory=None, initial_mask=0))]
    // Keep the typed Python constructor boundary explicit, including inherited masks.
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        effect: Py<PyAny>,
        exit_factory: Option<Py<PyAny>>,
        combine_factory: Option<Py<PyAny>>,
        scope: Option<Py<ScopeState>>,
        services: Option<Py<PyDict>>,
        recover_factory: Option<Py<PyAny>>,
        initial_mask: usize,
    ) -> PyResult<Self> {
        effect.bind(py).extract::<PyRef<'_, Node>>()?;
        let env = match services {
            Some(services) => services.bind(py).copy()?.unbind(),
            None => PyDict::new(py).unbind(),
        };
        Ok(Self {
            current: Some(effect),
            frames: Vec::new(),
            env: Some(env),
            value: None,
            channel: 0,
            pending: false,
            pending_next: None,
            done: false,
            scope,
            exit_factory,
            combine_factory,
            recover_factory,
            mask: initial_mask,
            interrupt_pending: false,
            interrupted: false,
            transitions: 0,
            atomic_success: false,
        })
    }
    #[getter]
    fn masked(&self) -> bool {
        self.mask != 0
    }
    #[getter]
    fn transitions(&self) -> u64 {
        self.transitions
    }
    fn interrupt(&mut self) {
        if !self.interrupted {
            self.interrupt_pending = true;
        }
    }
    fn cancel_wait(&mut self) {
        self.pending = false;
        self.pending_next = None;
        self.interrupt();
    }
    fn fail_external(&mut self, error: Py<PyAny>) -> PyResult<()> {
        if self.done {
            return Err(PyRuntimeError::new_err("machine is completed"));
        }
        self.pending = false;
        self.pending_next = None;
        self.current = None;
        self.channel = 2;
        self.value = Some(error);
        self.atomic_success = false;
        Ok(())
    }
    fn resume(&mut self, value: Py<PyAny>, defect: bool) -> PyResult<()> {
        if !self.pending {
            return Err(PyRuntimeError::new_err("machine is not awaiting"));
        }
        self.pending = false;
        self.channel = if defect { 2 } else { 0 };
        if let Some(next) = self.pending_next.take().filter(|_| !defect) {
            self.current = Some(next);
            self.value = None;
        } else {
            self.value = Some(value);
        }
        Ok(())
    }
    fn advance_budget(&mut self, py: Python<'_>, budget: usize) -> PyResult<(u8, Py<PyAny>, u64)> {
        let before = self.transitions;
        let (status, value) = self.advance(py, budget)?;
        Ok((status, value, self.transitions.wrapping_sub(before)))
    }
    fn resume_budget(
        &mut self,
        py: Python<'_>,
        value: Py<PyAny>,
        budget: usize,
    ) -> PyResult<(u8, Py<PyAny>, u64)> {
        if budget > 1
            && self.pending
            && (!self.interrupt_pending || self.mask != 0)
            && matches!(self.frames.last(), Some(Frame::Callback(_)))
        {
            // A public callback resumes with the next instruction itself.
            // Charge the consumed frame without returning through dispatch.
            self.pending = false;
            self.frames.pop();
            self.current = Some(value);
            self.channel = 0;
            self.transitions = self.transitions.wrapping_add(1);
            let (status, result, spent) = self.advance_budget(py, budget - 1)?;
            return Ok((status, result, spent + 1));
        }
        self.resume(value, false)?;
        self.advance_budget(py, budget)
    }
    // 0=success, 1=expected failure, 2=defect, 3=await, 4=yield,
    // 5=interruption, 6=compound cause, 7=internal callback registration,
    // 8=public callback registration, 9=async-only public callback registration.
    fn advance(&mut self, py: Python<'_>, budget: usize) -> PyResult<(u8, Py<PyAny>)> {
        if budget == 0 {
            return Err(PyValueError::new_err("budget must be positive"));
        }
        if self.pending || self.done {
            return Err(PyRuntimeError::new_err("machine is awaiting or completed"));
        }
        let env = self
            .env
            .as_ref()
            .ok_or_else(|| PyRuntimeError::new_err("cleared machine"))?
            .clone_ref(py);
        let mut remaining = budget;
        while remaining > 0 || self.atomic_success {
            remaining = remaining.saturating_sub(1);
            self.transitions = self.transitions.wrapping_add(1);
            if self.interrupt_pending && self.mask == 0 && !self.atomic_success {
                self.interrupt_pending = false;
                self.interrupted = true;
                let interrupt = Outcome {
                    channel: 5,
                    value: py.None(),
                };
                let outcome = if self.current.is_none() && self.channel != 0 {
                    let previous = self.take_outcome(py);
                    self.merge(py, previous, interrupt)?
                } else {
                    interrupt
                };
                self.set_outcome(outcome);
            }
            if let Some(current) = self.current.take() {
                let fields = current.bind(py).extract::<PyRef<'_, Node>>().map(|n| {
                    (
                        n.op,
                        n.arg.as_ref().map(|x| x.clone_ref(py)),
                        n.aux.as_ref().map(|x| x.clone_ref(py)),
                        n.extra.as_ref().map(|x| x.clone_ref(py)),
                    )
                });
                let (op, arg, aux, extra) = match fields {
                    Ok(fields) => fields,
                    Err(error) => {
                        self.defect(py, error.into());
                        continue;
                    }
                };
                let Some(arg) = arg else {
                    self.defect(py, PyRuntimeError::new_err("cleared instruction"));
                    continue;
                };
                match op {
                    0 | 4 | 10 | 18 => {
                        self.value = Some(arg);
                        self.channel = match op {
                            4 => 1,
                            10 => 2,
                            18 => 6,
                            _ => 0,
                        };
                    }
                    1 | 9 | 30 => match arg.call0(py) {
                        Ok(value) => {
                            self.channel = 0;
                            if op == 30 {
                                let settled = value
                                    .bind(py)
                                    .extract::<PyRef<'_, Node>>()
                                    .ok()
                                    .and_then(|node| node.known(py));
                                if let Some((channel, result)) = settled {
                                    self.channel = channel;
                                    self.value = Some(result);
                                    self.atomic_success = channel == 0;
                                } else {
                                    self.current = Some(value);
                                }
                            } else if op == 9 {
                                self.current = Some(value);
                            } else {
                                self.value = Some(value);
                            }
                        }
                        Err(error) => self.defect(py, error),
                    },
                    2 | 3 | 5 | 11 | 12 | 13 | 20 | 26 => {
                        let aux = match aux {
                            Some(aux) => aux,
                            None if op == 12 => py.None(),
                            None => {
                                self.defect(py, PyTypeError::new_err("missing continuation"));
                                continue;
                            }
                        };
                        self.frames.push(match op {
                            2 => Frame::Map(aux),
                            3 => Frame::Bind(aux),
                            5 => Frame::Catch(aux),
                            11 => Frame::Then(aux),
                            12 => Frame::As(aux),
                            20 => Frame::CatchCause(aux),
                            26 => Frame::MapError(aux),
                            _ => Frame::Finalize(aux),
                        });
                        self.current = Some(arg);
                    }
                    6 => match env.bind(py).get_item(arg.bind(py))? {
                        Some(value) => {
                            self.value = Some(value.unbind());
                            self.channel = 0;
                        }
                        None => match arg.bind(py).getattr("default") {
                            Ok(default) => match default.call0() {
                                Ok(value) => {
                                    self.value = Some(value.unbind());
                                    self.channel = 0;
                                }
                                Err(error) => self.defect(py, error),
                            },
                            Err(_) => {
                                self.defect(py, PyLookupError::new_err("service not provided"))
                            }
                        },
                    },
                    7 => {
                        let Some(key) = aux else {
                            self.defect(py, PyTypeError::new_err("missing key"));
                            continue;
                        };
                        let previous = env.bind(py).get_item(key.bind(py))?.map(Bound::unbind);
                        env.bind(py)
                            .set_item(key.bind(py), extra.unwrap_or_else(|| py.None()))?;
                        self.frames.push(Frame::Restore(key, previous));
                        self.current = Some(arg);
                    }
                    8 => match arg.call0(py) {
                        Ok(awaitable) => {
                            self.pending = true;
                            return Ok((3, awaitable));
                        }
                        Err(error) => self.defect(py, error),
                    },
                    14 => {
                        let open = self
                            .scope
                            .as_ref()
                            .is_some_and(|scope| !scope.borrow(py).closed);
                        if !open {
                            self.defect(
                                py,
                                PyRuntimeError::new_err("acquire_release requires an open Scope"),
                            );
                            continue;
                        }
                        let release = aux.ok_or_else(|| PyTypeError::new_err("missing release"))?;
                        self.mask += 1;
                        self.frames.push(Frame::Register(release));
                        self.current = Some(arg);
                    }
                    15 => {
                        let scope = Py::new(py, ScopeState::new())?;
                        let old = self.scope.replace(scope.clone_ref(py));
                        self.frames.push(Frame::Scoped(scope, old));
                        self.current = Some(arg);
                    }
                    16 => {
                        let scope = arg.extract::<Py<ScopeState>>(py)?;
                        let exit =
                            aux.ok_or_else(|| PyTypeError::new_err("missing closing Exit"))?;
                        let old = self.scope.as_ref().map(|x| x.clone_ref(py));
                        self.close_scope(
                            py,
                            scope,
                            old,
                            Outcome {
                                channel: 0,
                                value: py.None(),
                            },
                            exit,
                            env.bind(py),
                        )?;
                    }
                    17 => {
                        let iterator = match arg.bind(py).try_iter() {
                            Ok(it) => it.unbind(),
                            Err(error) => {
                                self.defect(py, error);
                                continue;
                            }
                        };
                        let f =
                            aux.ok_or_else(|| PyTypeError::new_err("missing traversal callback"))?;
                        self.next_item(py, iterator, f, PyList::empty(py).unbind());
                    }
                    19 => {
                        let scope = self.scope.as_ref().map(|scope| scope.clone_ref(py));
                        match arg.call1(py, (scope, env.bind(py).copy()?)) {
                            Ok(awaitable) => {
                                self.pending = true;
                                return Ok((3, awaitable));
                            }
                            Err(error) => self.defect(py, error),
                        }
                    }
                    21 => {
                        self.frames.push(Frame::Exit);
                        self.current = Some(arg);
                    }
                    22 => {
                        let scope = self.scope.as_ref().map(|scope| scope.clone_ref(py));
                        match arg.call1(py, (scope, env.bind(py).copy()?)) {
                            Ok(node) => self.current = Some(node),
                            Err(error) => self.defect(py, error),
                        }
                    }
                    23 => {
                        let mask = aux
                            .ok_or_else(|| PyTypeError::new_err("missing mask"))?
                            .extract::<usize>(py)?;
                        self.frames.push(Frame::Mask(self.mask));
                        self.mask = mask;
                        self.current = Some(arg);
                    }
                    24 => {
                        let previous = self.mask;
                        self.frames.push(Frame::Mask(previous));
                        self.mask += 1;
                        match arg.call1(py, (previous,)) {
                            Ok(node) => self.current = Some(node),
                            Err(error) => self.defect(py, error),
                        }
                    }
                    25 => {
                        let generator_type =
                            aux.ok_or_else(|| PyTypeError::new_err("missing generator type"))?;
                        let effect_type =
                            extra.ok_or_else(|| PyTypeError::new_err("missing effect type"))?;
                        match arg.call0(py).and_then(|iterator| {
                            if !iterator.bind(py).is_instance(generator_type.bind(py))? {
                                return Err(PyTypeError::new_err(
                                    "gen expects a generator function",
                                ));
                            }
                            iterator
                                .into_bound(py)
                                .cast_into::<PyIterator>()
                                .map(Bound::unbind)
                                .map_err(Into::into)
                        }) {
                            Ok(iterator) => {
                                self.channel = 0;
                                self.value = None;
                                self.step_generator(
                                    py,
                                    iterator,
                                    effect_type,
                                    &mut remaining,
                                    env.bind(py),
                                )?;
                            }
                            Err(error) => self.defect(py, error),
                        }
                    }
                    27 => match &self.scope {
                        Some(scope) => {
                            self.value = Some(scope.clone_ref(py).into_any());
                            self.channel = 0;
                        }
                        None => self.defect(py, PyRuntimeError::new_err("no current Scope")),
                    },
                    28 => {
                        let scope = aux
                            .ok_or_else(|| PyTypeError::new_err("missing scope"))?
                            .extract::<Py<ScopeState>>(py)?;
                        if scope.borrow(py).closed {
                            self.defect(py, PyRuntimeError::new_err("scope is closed"));
                        } else {
                            let old = self.scope.replace(scope);
                            self.frames.push(Frame::ScopeRestore(old));
                            self.current = Some(arg);
                        }
                    }
                    29 => {
                        self.pending = true;
                        // Notification-only waits can continue directly at a
                        // prepared operation; an interrupt still precedes it.
                        self.pending_next = aux;
                        return Ok((7, arg));
                    }
                    31 => {
                        let iterator = arg.extract::<Py<PyIterator>>(py)?;
                        let f =
                            aux.ok_or_else(|| PyTypeError::new_err("missing worker callback"))?;
                        let result = extra
                            .ok_or_else(|| PyTypeError::new_err("missing worker results"))?
                            .extract::<Py<PyList>>(py)?;
                        self.next_work(py, iterator, f, result);
                    }
                    // Register and install protected withdrawal as one step.
                    // Immediate results need neither a suspension nor a frame.
                    32 | 33 => match arg
                        .call0(py)
                        .and_then(|result| result.extract::<(Py<PyAny>, Option<Py<PyAny>>)>(py))
                    {
                        Ok((next, Some(finalizer))) => {
                            self.frames.push(Frame::Callback(finalizer));
                            self.pending = true;
                            return Ok((if op == 32 { 8 } else { 9 }, next));
                        }
                        Ok((next, None)) => {
                            self.current = Some(next);
                            self.channel = 0;
                        }
                        Err(error) => self.defect(py, error),
                    },
                    _ => self.defect(py, PyTypeError::new_err("unknown instruction")),
                }
            } else if let Some(frame) = self.frames.pop() {
                match frame {
                    Frame::Generator(iterator, effect_type) => {
                        if self.channel == 0 {
                            self.step_generator(
                                py,
                                iterator,
                                effect_type,
                                &mut remaining,
                                env.bind(py),
                            )?;
                        } else {
                            self.close_generator(py, iterator)?;
                        }
                    }
                    Frame::Map(f) if self.channel == 0 => self.callback(py, f, false),
                    Frame::Bind(f) if self.channel == 0 => self.callback(py, f, true),
                    Frame::Catch(f) if self.channel == 1 => self.callback(py, f, true),
                    Frame::Catch(f) if self.channel == 6 => {
                        let cause = self.value.take().unwrap_or_else(|| py.None());
                        let factory = self
                            .recover_factory
                            .as_ref()
                            .ok_or_else(|| PyRuntimeError::new_err("missing recovery factory"))?;
                        let (recoverable, value) = factory
                            .call1(py, (cause,))?
                            .extract::<(bool, Py<PyAny>)>(py)?;
                        self.value = Some(value);
                        if recoverable {
                            self.callback(py, f, true);
                        }
                    }
                    Frame::CatchCause(f) if self.channel != 0 => {
                        let outcome = self.take_outcome(py);
                        self.value = Some(self.exit(py, &outcome)?.getattr(py, "cause")?);
                        self.callback(py, f, true);
                    }
                    Frame::MapError(f) if self.channel == 1 => {
                        self.callback(py, f, false);
                        if self.channel == 0 {
                            self.channel = 1;
                        }
                    }
                    Frame::MapError(f) if self.channel == 6 => {
                        let cause = self.value.take().unwrap_or_else(|| py.None());
                        match cause.call_method1(py, "map", (f,)) {
                            Ok(value) => self.value = Some(value),
                            Err(error) => self.defect(py, error),
                        }
                    }
                    Frame::Exit => {
                        let outcome = self.take_outcome(py);
                        self.value = Some(self.exit(py, &outcome)?);
                        self.channel = 0;
                    }
                    Frame::Mask(previous) => self.mask = previous,
                    Frame::ScopeRestore(old) => self.scope = old,
                    Frame::Then(next) if self.channel == 0 => {
                        self.atomic_success = false;
                        self.current = Some(next);
                        self.value = None;
                    }
                    Frame::As(value) if self.channel == 0 => {
                        self.atomic_success = false;
                        self.value = Some(value);
                    }
                    Frame::Restore(key, old) => {
                        if let Some(value) = old {
                            env.bind(py).set_item(key.bind(py), value)?;
                        } else {
                            env.bind(py).del_item(key.bind(py))?;
                        }
                    }
                    Frame::Callback(_) if self.channel == 0 => {
                        self.current = self.value.take();
                    }
                    Frame::Finalize(f) | Frame::Callback(f) => {
                        self.atomic_success = false;
                        let outcome = self.take_outcome(py);
                        let exit = self.exit(py, &outcome)?;
                        self.mask += 1;
                        self.frames.push(Frame::AfterFinalizer(outcome));
                        match f.call1(py, (exit,)) {
                            Ok(node) => {
                                self.current = Some(node);
                                self.channel = 0;
                            }
                            Err(error) => self.defect(py, error),
                        }
                    }
                    Frame::AfterFinalizer(previous) => {
                        let next = self.take_outcome(py);
                        let outcome = self.merge(py, previous, next)?;
                        self.mask -= 1;
                        self.set_outcome(outcome);
                    }
                    Frame::Register(f) => {
                        self.atomic_success = false;
                        if self.channel == 0 {
                            let release = Release {
                                f,
                                value: self.value.as_ref().unwrap().clone_ref(py),
                                env: env.bind(py).copy()?.unbind(),
                            };
                            let late = {
                                let mut state = self.scope.as_ref().unwrap().borrow_mut(py);
                                if let Some(exit) = state.closing_exit.as_ref() {
                                    Some((release, exit.clone_ref(py)))
                                } else {
                                    state.releases.push(release);
                                    None
                                }
                            };
                            if let Some((release, exit)) = late {
                                // The owner closed while masked acquisition
                                // awaited. Release now, under the acquisition
                                // mask, using that owner's original exit.
                                let acquired = self.take_outcome(py);
                                self.frames.push(Frame::AfterFinalizer(acquired));
                                match release.f.call1(py, (release.value, exit)) {
                                    Ok(node) => {
                                        self.current = Some(node);
                                        self.channel = 0;
                                    }
                                    Err(error) => self.defect(py, error),
                                }
                                continue;
                            }
                        }
                        self.mask -= 1;
                    }
                    Frame::Scoped(scope, old) => {
                        let outcome = self.take_outcome(py);
                        let exit = self.exit(py, &outcome)?;
                        self.close_scope(py, scope, old, outcome, exit, env.bind(py))?;
                    }
                    Frame::ScopeResume(mut chain) => {
                        let next = self.take_outcome(py);
                        chain.outcome = self.merge(py, chain.outcome, next)?;
                        self.next_release(py, chain, env.bind(py))?;
                    }
                    Frame::Each(iterator, f, result) if self.channel == 0 => {
                        self.atomic_success = false;
                        result
                            .bind(py)
                            .append(self.value.take().unwrap_or_else(|| py.None()))?;
                        self.next_item(py, iterator, f, result);
                    }
                    Frame::Work(index, iterator, f, result) if self.channel == 0 => {
                        self.atomic_success = false;
                        result
                            .bind(py)
                            .set_item(index, self.value.take().unwrap_or_else(|| py.None()))?;
                        self.next_work(py, iterator, f, result);
                    }
                    _ => {}
                }
            } else {
                self.done = true;
                return Ok((self.channel, self.value.take().unwrap_or_else(|| py.None())));
            }
        }
        Ok((4, py.None()))
    }
    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        visit.call(&self.current)?;
        visit.call(&self.pending_next)?;
        visit.call(&self.value)?;
        visit.call(&self.env)?;
        visit.call(&self.scope)?;
        visit.call(&self.exit_factory)?;
        visit.call(&self.combine_factory)?;
        visit.call(&self.recover_factory)?;
        for frame in &self.frames {
            match frame {
                Frame::Map(f)
                | Frame::Bind(f)
                | Frame::Catch(f)
                | Frame::CatchCause(f)
                | Frame::MapError(f)
                | Frame::Then(f)
                | Frame::As(f)
                | Frame::Finalize(f)
                | Frame::Callback(f)
                | Frame::Register(f) => visit.call(f)?,
                Frame::Generator(iterator, effect_type) => {
                    visit.call(iterator)?;
                    visit.call(effect_type)?;
                }
                Frame::Restore(k, v) => {
                    visit.call(k)?;
                    visit.call(v)?;
                }
                Frame::AfterFinalizer(outcome) => visit.call(&outcome.value)?,
                Frame::Scoped(scope, old) => {
                    visit.call(scope)?;
                    visit.call(old)?;
                }
                Frame::ScopeRestore(old) => visit.call(old)?,
                Frame::Exit | Frame::Mask(_) => {}
                Frame::ScopeResume(chain) => {
                    visit.call(&chain.outcome.value)?;
                    visit.call(&chain.exit)?;
                    visit.call(&chain.restore_scope)?;
                    visit.call(&chain.restore_env)?;
                    for release in &chain.remaining {
                        release.visit(&visit)?;
                    }
                }
                Frame::Each(it, f, result) | Frame::Work(_, it, f, result) => {
                    visit.call(it)?;
                    visit.call(f)?;
                    visit.call(result)?;
                }
            }
        }
        Ok(())
    }
    fn __clear__(&mut self) {
        self.current = None;
        self.pending_next = None;
        self.value = None;
        self.frames.clear();
        self.env = None;
        self.scope = None;
        self.exit_factory = None;
        self.combine_factory = None;
        self.recover_factory = None;
        self.done = true;
    }
}
#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Node>()?;
    m.add_class::<Machine>()?;
    m.add_class::<ScopeState>()?;
    Ok(())
}
