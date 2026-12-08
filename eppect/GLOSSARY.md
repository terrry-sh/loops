# Eppect

Eppect describes computations and their service requirements using the Effect
model. This glossary defines the language used to discuss that model in Python.

## Language

**Effect**

A lazy description of a computation, including the value it can produce, its
expected failures, and its service requirements.

**Service**

A capability supplied to an effect, such as database access or a clock.

**Service key**

An identity distinguishing one required service from another, independently of
their interfaces or implementations.

_Avoid_: Service tag

**Requirement**

A service key naming a capability that must be supplied for an effect to execute.

**Context**

A collection of supplied services indexed by service key.

**Expected failure**

A failure explicitly represented in an effect's declared error channel.

**Defect**

An unexpected failure outside the declared error channel, such as an exception
escaping a callback.

**Interruption**

Termination requested by cancellation, distinct from expected failure and defect.

**Exit**

The evaluated outcome of an effect: either a success value or a failure cause.

**Cause**

An ordered description of the expected failures, defects, and interruptions
responsible for a computation ending unsuccessfully.

**Fiber**

A running instance of an effect, with an observable outcome and interruption control.

**Managed root**

A fiber owned by a managed runtime until its execution and finalizers complete.

**Child fiber**

A fiber supervised by a parent fiber, whose completion includes the end of its
children's execution and finalizers.

**Scoped fiber**

A fiber owned by a resource scope, which can outlive the parent that started it.

**Scope**

A resource lifetime that owns the finalizers for resources acquired within it.

**Finalizer**

An effect run when a computation or resource scope ends, including during interruption.

**Interruption mask**

A boundary during which requested interruption is deferred so acquisition or
finalization can reach a safe completion point.

**Layer**

A description of how to build service implementations, including their requirements
and resource lifetimes.

**Managed runtime**

An owner of shared layer resources and the root fibers executed with those services.

**Memo map**

A collection of shared layer builds and their owners, allowing the same layer's
services and resources to be reused across dependent layers or runtime owners.

**Provision**

Satisfaction of selected service requirements while preserving unrelated requirements.

**Stream**

A description of a sequence whose production can fail, depend on services, and
own resources while it is consumed.

**Sink**

A consumer of stream values that produces a result and can finish before its
upstream sequence ends.

**Channel**

A reusable transformation between stream stages.
