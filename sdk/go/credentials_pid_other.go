//go:build !unix

package loom

// Signal zero is not a harmless liveness query on Windows.
func credentialPIDDead(int) bool { return false }
