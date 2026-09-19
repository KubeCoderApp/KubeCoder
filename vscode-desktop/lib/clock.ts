// The extension's clock: the current time, and one cancellable timer.
//
// It is an interface rather than a direct `setTimeout` because the waits it paces run to minutes —
// the capacity panel's tick, the timers view's day watch: the wiring harness substitutes this
// module for a clock that moves only when a test moves it, so they are stepped rather than waited
// out.
//
// `vscode`-free like the rest of lib/.

export interface ClockTimer {
  // Drops the callback if it has not run yet. Cancelling a timer that already ran does nothing.
  cancel(): void;
}

export interface Clock {
  // The wall-clock time in milliseconds — the timers view reads the date off it. Two readings of
  // it are what a gap is measured across.
  now(): number;
  // Runs `run` once, `delayMs` from now.
  after(delayMs: number, run: () => void): ClockTimer;
}

export const systemClock: Clock = {
  now: (): number => Date.now(),
  after: (delayMs: number, run: () => void): ClockTimer => {
    const timer = setTimeout(run, delayMs);
    return {
      cancel: (): void => {
        clearTimeout(timer);
      },
    };
  },
};
