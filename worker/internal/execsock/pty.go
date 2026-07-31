package execsock

import (
	"fmt"
	"os"
	"strconv"
	"syscall"

	"golang.org/x/sys/unix"
)

// openPTY allocates a pty pair the classic Linux way: open the multiplexer, unlock the pair, ask
// for its number, then open the matching slave. Both ends are opened O_NOCTTY — the daemon must
// never acquire the pty as its OWN controlling terminal; the child claims it through
// SysProcAttr.Setctty after it has become a session leader.
//
// The master is what travels back to the client, and the slave is what the child gets as its stdio;
// neither may be retained by the daemon past the start of the command.
func openPTY() (master, slave *os.File, err error) {
	m, err := os.OpenFile("/dev/ptmx", os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		return nil, nil, fmt.Errorf("open /dev/ptmx: %w", err)
	}
	if err := unix.IoctlSetPointerInt(int(m.Fd()), unix.TIOCSPTLCK, 0); err != nil {
		_ = m.Close()
		return nil, nil, fmt.Errorf("unlock pty: %w", err)
	}
	n, err := unix.IoctlGetInt(int(m.Fd()), unix.TIOCGPTN)
	if err != nil {
		_ = m.Close()
		return nil, nil, fmt.Errorf("read pty number: %w", err)
	}
	name := "/dev/pts/" + strconv.Itoa(n)
	s, err := os.OpenFile(name, os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		_ = m.Close()
		return nil, nil, fmt.Errorf("open %s: %w", name, err)
	}
	return m, s, nil
}

// setWinsize applies the request's initial terminal size to the pty. Both ends address the same
// terminal, so setting it on the master is what the child reads back through its slave. Every later
// resize is the client's own local ioctl on the master it was handed — no resize channel crosses the
// socket.
func setWinsize(master *os.File, rows, cols uint16) error {
	if err := unix.IoctlSetWinsize(int(master.Fd()), unix.TIOCSWINSZ, &unix.Winsize{Row: rows, Col: cols}); err != nil {
		return fmt.Errorf("set pty window size: %w", err)
	}
	return nil
}
