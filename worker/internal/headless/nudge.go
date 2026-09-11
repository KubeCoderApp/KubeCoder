package headless

import (
	"fmt"
	"strings"
	"time"
)

// nudgeQuietWindow is how long the stream must stay silent, after a `result` that leaves tasks
// running, before the worker nudges the model about them (turnTracker.nudgeDue). Any line restarts
// it, so a running sub-agent, which streams `task_progress`, is not nudged.
const nudgeQuietWindow = 60 * time.Second

// nudgeWaiting is the reply the nudge asks for from a model deliberately waiting on its tasks.
const nudgeWaiting = "WAITING"

// namedTask is one running task a nudge names.
type namedTask struct {
	id          string
	description string
}

// nudgeMessage is the user message the worker writes into the session's stdin. It is capture.sh's
// NUDGE (worker/internal/claudeshim/goldens), the text the nudge captures were driven with.
func nudgeMessage(tasks []namedTask) string {
	named := make([]string, len(tasks))
	for i, k := range tasks {
		named[i] = fmt.Sprintf("`%s` (`%s`)", k.id, k.description)
	}
	return "[KubeCoder worker] Your turn ended while background tasks are still running: " +
		strings.Join(named, ", ") + ". This headless session cannot report your answer until they " +
		"exit. If you no longer need a task, stop it with the TaskStop tool. If you are deliberately " +
		"waiting on it, reply " + nudgeWaiting + " and end your turn."
}
