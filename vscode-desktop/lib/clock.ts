// The clock behind the capacity panel's cadence: the current time, and one cancellable timer.
//
// It is an interface rather than a direct `setTimeout` because the cadence it paces is five
// minutes long: the wiring harness substitutes this module for a clock that moves only when a
// test moves it, so the tick and the gap under it are stepped rather than waited out.
//
// `vscode`-free like the rest of lib/.

export interface ClockTimer {
  // Drops the callback if it has not run yet. Cancelling a timer that already ran does nothing.
  cancel(): void;
}

export interface Clock {
  // The current time in milliseconds. Two readings of it are what a gap is measured across.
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
