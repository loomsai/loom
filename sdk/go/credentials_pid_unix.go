//go:build unix

package loom

import (
	"errors"

	"golang.org/x/sys/unix"
)

func credentialPIDDead(pid int) bool { return errors.Is(unix.Kill(pid, 0), unix.ESRCH) }
