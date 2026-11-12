package controllerclient

// SetupStatus is the worker-local decode of the self-read's `setup` blob, the advisory pod-start
// setup sequence as the worker last reported it: the tolerant subset `kc` reads, each step's name
// and status. The blob's `overall` is deliberately not decoded: it reads `failed` from the first
// failed step on while later steps still run, and `succeeded` in every gap between two steps, so
// it says neither that setup has ended nor that it is running.
type SetupStatus struct {
	Steps []SetupStep `json:"steps"`
}

// SetupStep is one step of the setup sequence: its derived name (`apt-install`,
// `project-setup-<repoDir>`, `setup-<n>`) and its status, one of the wire's `running`,
// `succeeded`, `failed` and `skipped`.
type SetupStep struct {
	Name   string `json:"name"`
	Status string `json:"status"`
}

const (
	setupStepRunning = "running"
	setupStepFailed  = "failed"
)

// statusRunning is the one Environment status the setup state is reported beside.
const statusRunning = "running"

// SetupState is where an environment's pod-start setup stands, as `kc` reports it. Its values are
// the `setup` field of `kc env describe --output=json`.
type SetupState string

const (
	// SetupStateRunning: the sequence has not ended. A step that already failed does not end it.
	SetupStateRunning SetupState = "running"
	// SetupStateDone: the sequence ended and no step failed.
	SetupStateDone SetupState = "done"
	// SetupStateFailed: the sequence ended and a step failed.
	SetupStateFailed SetupState = "failed"
	// SetupStateNotReported: the controller holds no setup report from this pod's worker. It is
	// not SetupStateDone: the sequence may not have begun.
	SetupStateNotReported SetupState = "not-reported"
)

// SetupState derives the setup state from the self-read. SetupRunning alone says whether the
// sequence is still running; the steps say only how an ended sequence went.
func (e Environment) SetupState() SetupState {
	switch {
	case e.SetupRunning:
		return SetupStateRunning
	case e.Setup == nil:
		return SetupStateNotReported
	case e.Setup.hasStep(setupStepFailed):
		return SetupStateFailed
	default:
		return SetupStateDone
	}
}

// StatusText is the environment's status as `kc status` and `kc env describe` print it: the
// controller's status, and for a running environment the setup state beside it. Running setup
// names the step that is running, and no step in the gap between one step's outcome and the next
// step's start. A status other than `running` prints alone.
func (e Environment) StatusText() string {
	if e.Status != statusRunning {
		return e.Status
	}
	switch e.SetupState() {
	case SetupStateRunning:
		if step := e.runningStep(); step != "" {
			return e.Status + ", setting up: " + step
		}
		return e.Status + ", setting up"
	case SetupStateFailed:
		return e.Status + ", setup failed"
	case SetupStateNotReported:
		return e.Status + ", setup not reported yet"
	default:
		return e.Status
	}
}

// runningStep is the name of the step the sequence is running now, or "" when it is between two
// steps or has reported none.
func (e Environment) runningStep() string {
	if e.Setup == nil {
		return ""
	}
	for i := len(e.Setup.Steps) - 1; i >= 0; i-- {
		if e.Setup.Steps[i].Status == setupStepRunning {
			return e.Setup.Steps[i].Name
		}
	}
	return ""
}

func (s *SetupStatus) hasStep(status string) bool {
	for _, step := range s.Steps {
		if step.Status == status {
			return true
		}
	}
	return false
}
