package main

import (
	"errors"
	"io"
	"os"
	"runtime"
	"strings"
)

func readJoinKey(path string) (string, error) {
	return readPrivateSecret(path, "Fleet key file must be a private regular file containing one key")
}

// takeJoinToken reads a join token from a private file and removes the file:
// the token is single use, so nothing is left to read once the node has it.
// A program that starts the node for the user (the desktop client) passes the
// token this way, so it never appears in a process list.
func takeJoinToken(path string) (string, error) {
	token, err := readPrivateSecret(path, "join token file must be a private regular file containing one token")
	if err != nil {
		return "", err
	}
	if err := os.Remove(path); err != nil {
		return "", errors.New("join token file could not be removed after reading: " + err.Error())
	}
	return token, nil
}

func readPrivateSecret(path, message string) (string, error) {
	invalid := errors.New(message)
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() || info.Size() > 8194 {
		return "", invalid
	}
	f, err := os.Open(path)
	if err != nil {
		return "", invalid
	}
	defer f.Close()
	current, err := f.Stat()
	if err != nil || !os.SameFile(info, current) || !current.Mode().IsRegular() ||
		(runtime.GOOS != "windows" && current.Mode().Perm()&0077 != 0) {
		return "", invalid
	}
	data, err := io.ReadAll(io.LimitReader(f, 8195))
	if err != nil || len(data) > 8194 {
		return "", invalid
	}
	key := strings.TrimSpace(string(data))
	if key == "" || strings.ContainsAny(key, "\r\n\t ") {
		return "", invalid
	}
	return key, nil
}
