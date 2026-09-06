package claudeshim

import (
	"bufio"
	"io"
	"strings"
	"time"
)

// interactive runs the launch line's mode: the artefacts a live session holds — the status file the
// worker's activity reader judges a restart by, and a transcript its title and last-activity
// derivations read — then the SessionStart hooks, then one turn per line on stdin.
//
// The order is the contract: the status file and the transcript exist BEFORE the SessionStart hook
// reports the session to the worker, so nothing the hook triggers can read a session that has left
// no artefact yet.
func (s *shim) interactive() int {
	if err := s.writeStatus(); err != nil {
		return s.fail(err)
	}
	defer s.removeStatus()

	// The launch line's positional prompt has two sources: the resume nudge on a resume, and the
	// create's own first instruction on a fresh launch. Without one the session opens on the
	// capture's own first turn.
	start, turn, err := s.interactiveRecords(s.inv.prompt, time.Now())
	if err != nil {
		return s.fail(err)
	}
	if err := s.appendTranscript(append(start, turn...)); err != nil {
		return s.fail(err)
	}
	if err := s.runSessionStartHooks(nil); err != nil {
		return s.fail(err)
	}
	return s.stdinLoop()
}

// stdinLoop answers typed lines until stdin ends or the run is interrupted. The real binary holds
// its pane on stdin, so this is where an interactive shim spends its life: under tmux stdin is the
// pane's tty and never reaches EOF, and the run ends when the pane is killed instead.
func (s *shim) stdinLoop() int {
	lines, release := readLines(s.opts.Stdin)
	defer close(release)

	for {
		var read stdinLine
		select {
		case <-s.opts.Interrupt:
			return 0
		case read = <-lines:
		}
		if prompt := strings.TrimSpace(read.text); prompt != "" {
			if err := s.interactiveTurn(prompt); err != nil {
				return s.fail(err)
			}
		}
		if read.err != nil {
			if read.err == io.EOF {
				return 0
			}
			return s.fail(read.err)
		}
	}
}

// interactiveTurn answers one typed line: the turn-boundary hooks the worker registers around the
// records it appends — UserPromptSubmit before the prompt lands in the transcript, Stop once the
// answer is in it.
func (s *shim) interactiveTurn(prompt string) error {
	s.log.write(logLine{Event: "stdin", Text: prompt})

	promptID := newUUID()
	submitted, err := s.userPromptSubmitPayload(prompt, promptID)
	if err != nil {
		return err
	}
	if err := s.runHooks(hookEventUserPromptSubmit, "", submitted, nil); err != nil {
		return err
	}

	_, turn, err := s.interactiveRecords(prompt, time.Now())
	if err != nil {
		return err
	}
	if err := s.appendTranscript(turn); err != nil {
		return err
	}

	stopped, err := s.stopPayload(assistantTextOf(turn), promptID)
	if err != nil {
		return err
	}
	return s.runHooks(hookEventStop, "", stopped, nil)
}

// stdinLine is one read off stdin: the line and how the read ended. A final line without a newline
// arrives together with io.EOF, so both fields carry.
type stdinLine struct {
	text string
	err  error
}

// readLines pumps stdin into a channel so the loop can wait on a typed line and on the interrupt at
// once. Closing the returned channel releases the goroutine at its SEND once a read does return; it
// cannot reach into the read itself, so a reader parked on a tty stays parked until the process
// exits — which under tmux is what ends it.
func readLines(stdin io.Reader) (<-chan stdinLine, chan<- struct{}) {
	lines := make(chan stdinLine)
	release := make(chan struct{})
	go func() {
		reader := bufio.NewReader(stdin)
		for {
			text, err := reader.ReadString('\n')
			select {
			case lines <- stdinLine{text: text, err: err}:
			case <-release:
				return
			}
			if err != nil {
				return
			}
		}
	}()
	return lines, release
}
