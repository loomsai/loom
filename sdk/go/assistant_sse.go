package loom

import (
	"bufio"
	"bytes"
	"errors"
	"io"
	"unicode/utf8"
)

const (
	maxAssistantStreamBytes = 16 << 20
	maxAssistantFrameBytes  = 4 << 20
	maxAssistantTextBytes   = 4 << 20
)

var errAssistantEncoding = errors.New("Assistant event is not UTF-8")

type assistantFrames struct {
	reader    *bufio.Reader
	remaining int
	skipLF    bool
	start     bool
	line      []byte
	data      []byte
}

func newAssistantFrames(body io.Reader) assistantFrames {
	return assistantFrames{reader: bufio.NewReader(body), remaining: maxAssistantStreamBytes, start: true}
}

// next returns complete SSE data, folding multiple data lines with an LF.
// A truncated last event is never passed to the decoder.
func (r *assistantFrames) next() ([]byte, error) {
	r.data = r.data[:0]
	frameBytes := 0
	haveData := false
	for {
		if r.remaining == 0 || frameBytes == maxAssistantFrameBytes {
			return nil, errResponseTooLarge
		}
		b, err := r.reader.ReadByte()
		if err == io.EOF {
			return nil, errAssistantIncomplete
		}
		if err != nil {
			return nil, err
		}
		r.remaining--
		if r.skipLF {
			r.skipLF = false
			if b == '\n' {
				if frameBytes != 0 {
					frameBytes++
				}
				continue
			}
		}
		frameBytes++
		if b != '\r' && b != '\n' {
			r.line = append(r.line, b)
			continue
		}
		r.skipLF = b == '\r'
		line := r.line
		r.line = r.line[:0]
		if r.start {
			r.start = false
			line = bytes.TrimPrefix(line, []byte("\xef\xbb\xbf"))
		}
		if !utf8.Valid(line) {
			return nil, errAssistantEncoding
		}
		if len(line) == 0 {
			// Check for a delimiter LF only when it would exceed a byte limit.
			if r.skipLF && (frameBytes == maxAssistantFrameBytes || r.remaining == 0) {
				next, err := r.reader.Peek(1)
				if err != nil && err != io.EOF {
					return nil, err
				}
				if err == nil && next[0] == '\n' {
					return nil, errResponseTooLarge
				}
			}
			if haveData {
				return r.data, nil
			}
			frameBytes = 0
			continue
		}
		field, value, _ := bytes.Cut(line, []byte(":"))
		if bytes.Equal(field, []byte("data")) {
			if haveData {
				r.data = append(r.data, '\n')
			}
			r.data = append(r.data, bytes.TrimPrefix(value, []byte(" "))...)
			haveData = true
		}
	}
}
