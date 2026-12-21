package loom

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const defaultFileMaxBytes int64 = 64 << 20
const fileResponseMaxBytes int64 = 1 << 20

// KnowledgeUploadOptions controls format detection and the accepted input size.
type KnowledgeUploadOptions struct {
	ContentType string
	// MaxBytes defaults to 64 MiB when zero. Negative values are invalid.
	MaxBytes int64
}

// KnowledgeDownloadOptions bounds the bytes returned by Download.
type KnowledgeDownloadOptions struct {
	// MaxBytes defaults to 64 MiB when zero. Negative values are invalid.
	MaxBytes int64
}

// KnowledgeUploadOutput identifies a staged file. Ingest publishes it.
type KnowledgeUploadOutput struct {
	UploadID  string `json:"upload_id"`
	Namespace string `json:"namespace"`
	SHA256    string `json:"sha256"`
	Size      int64  `json:"size"`
	Filename  string `json:"filename"`
	Format    string `json:"format"`
	ExpiresAt string `json:"expires_at"`
}

// WithUploadContentType supplies a format hint independently of the filename.
func WithUploadContentType(value string) Option[KnowledgeUploadOptions] {
	return func(o *KnowledgeUploadOptions) { o.ContentType = value }
}

// WithUploadMaxBytes sets the input size limit for this upload.
func WithUploadMaxBytes(value int64) Option[KnowledgeUploadOptions] {
	return func(o *KnowledgeUploadOptions) { o.MaxBytes = value }
}

// WithDownloadMaxBytes sets the returned size limit for this download.
func WithDownloadMaxBytes(value int64) Option[KnowledgeDownloadOptions] {
	return func(o *KnowledgeDownloadOptions) { o.MaxBytes = value }
}

// Upload stages a local file for Ingest, using its base name as the filename.
// Only regular files are accepted. Reading is bounded by MaxBytes before sending.
func (s KnowledgeService) Upload(
	ctx context.Context, path string, opts ...Option[KnowledgeUploadOptions],
) (*KnowledgeUploadOutput, error) {
	const op = "knowledge.upload"
	responseCapture(ctx).store(nil)
	if _, err := s.client.fileScope(op); err != nil {
		return nil, err
	}
	options := applyOptions(opts)
	limit, err := fileLimit(op, options.MaxBytes)
	if err != nil {
		return nil, err
	}
	if strings.TrimSpace(path) == "" {
		return nil, fmt.Errorf("%s: path must not be empty", op)
	}
	data, err := readUploadFile(ctx, path, limit)
	if err != nil {
		return nil, err
	}
	return s.uploadBytes(ctx, data, filepath.Base(path), options)
}

func readUploadFile(ctx context.Context, path string, limit int64) ([]byte, error) {
	const op = "knowledge.upload"
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	info, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, fmt.Errorf("%s: path must refer to a regular file", op)
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	// Recheck the opened file; the path may have changed since Stat.
	info, err = file.Stat()
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, fmt.Errorf("%s: path must refer to a regular file", op)
	}
	if info.Size() > limit {
		return nil, fileSizeError(op, 0, "")
	}
	count := limit
	if count < math.MaxInt64 {
		count++
	}
	data, err := io.ReadAll(io.LimitReader(file, count))
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		return nil, fileSizeError(op, 0, "")
	}
	return data, nil
}

// UploadBytes stages bytes for Ingest; it does not publish a document.
// An uncertain upload is never automatically resent, even with an idempotency key.
func (s KnowledgeService) UploadBytes(
	ctx context.Context, data []byte, filename string, opts ...Option[KnowledgeUploadOptions],
) (*KnowledgeUploadOutput, error) {
	return s.uploadBytes(ctx, data, filename, applyOptions(opts))
}

func (s KnowledgeService) uploadBytes(
	ctx context.Context, data []byte, filename string, options KnowledgeUploadOptions,
) (*KnowledgeUploadOutput, error) {
	const op = "knowledge.upload"
	responseCapture(ctx).store(nil)
	query, err := s.client.fileScope(op)
	if err != nil {
		return nil, err
	}
	limit, err := fileLimit(op, options.MaxBytes)
	if err != nil {
		return nil, err
	}
	if len(data) == 0 || strings.TrimSpace(filename) == "" {
		return nil, fmt.Errorf("%s: data and filename must not be empty", op)
	}
	if int64(len(data)) > limit {
		return nil, fileSizeError(op, 0, "")
	}
	digest := sha256.Sum256(data)
	checksum := hex.EncodeToString(digest[:])
	query.Set("filename", filename)
	query.Set("content_type", options.ContentType)
	query.Set("sha256", checksum)
	raw, metadata, err := s.client.fileRequest(ctx, op, http.MethodPost, query, data, http.StatusCreated, fileResponseMaxBytes)
	if err != nil {
		return nil, err
	}
	var out KnowledgeUploadOutput
	if trimmed := bytes.TrimSpace(raw); len(trimmed) == 0 || trimmed[0] != '{' ||
		json.Unmarshal(raw, &out) != nil || out.UploadID == "" || out.Namespace == "" ||
		out.Filename == "" || out.Format == "" || out.ExpiresAt == "" ||
		out.Size != int64(len(data)) || out.SHA256 != checksum {
		return nil, invalidResponse(op, metadata.Status, raw, metadata.RequestID)
	}
	responseCapture(ctx).store(metadata)
	return &out, nil
}

// Download saves sourceURI to path with mode 0600, replacing it only on success.
// The parent directory must exist. Failures remove the temporary file.
func (s KnowledgeService) Download(
	ctx context.Context, sourceURI, path string, opts ...Option[KnowledgeDownloadOptions],
) error {
	responseCapture(ctx).store(nil)
	if strings.TrimSpace(path) == "" {
		return fmt.Errorf("knowledge.download: path must not be empty")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	file, err := os.CreateTemp(filepath.Dir(path), ".loom-download-*")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	defer file.Close()
	data, metadata, err := s.downloadBytes(ctx, sourceURI, applyOptions(opts))
	if err != nil {
		return err
	}
	if _, err := file.Write(data); err != nil {
		return err
	}
	if err := file.Close(); err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if err := os.Rename(file.Name(), path); err != nil {
		return err
	}
	responseCapture(ctx).store(metadata)
	return nil
}

// DownloadBytes returns the original bytes for sourceURI, or Markdown for a text document.
// Failures return nil bytes, including responses that exceed the size limit.
func (s KnowledgeService) DownloadBytes(
	ctx context.Context, sourceURI string, opts ...Option[KnowledgeDownloadOptions],
) ([]byte, error) {
	responseCapture(ctx).store(nil)
	data, metadata, err := s.downloadBytes(ctx, sourceURI, applyOptions(opts))
	if err != nil {
		return nil, err
	}
	responseCapture(ctx).store(metadata)
	return data, nil
}

func (s KnowledgeService) downloadBytes(
	ctx context.Context, sourceURI string, options KnowledgeDownloadOptions,
) ([]byte, *ResponseMetadata, error) {
	const op = "knowledge.download"
	query, err := s.client.fileScope(op)
	if err != nil {
		return nil, nil, err
	}
	limit, err := fileLimit(op, options.MaxBytes)
	if err != nil {
		return nil, nil, err
	}
	if strings.TrimSpace(sourceURI) == "" {
		return nil, nil, fmt.Errorf("%s: source URI must not be empty", op)
	}
	query.Set("source_uri", sourceURI)
	return s.client.fileRequest(ctx, op, http.MethodGet, query, nil, http.StatusOK, limit)
}

func (c *clientTransport) fileScope(op string) (url.Values, error) {
	if strings.TrimSpace(c.identity.Org) == "" || strings.TrimSpace(c.identity.Namespace) == "" {
		return nil, fmt.Errorf("%s: client org and namespace must not be empty", op)
	}
	return url.Values{"org": {c.identity.Org}, "namespace": {c.identity.Namespace}}, nil
}

func fileLimit(op string, value int64) (int64, error) {
	if value < 0 {
		return 0, fmt.Errorf("%s: MaxBytes must not be negative", op)
	}
	if value == 0 {
		return defaultFileMaxBytes, nil
	}
	return value, nil
}

func fileSizeError(op string, status int, requestID string) *Error {
	return &Error{Op: op, Status: status, Code: "PAYLOAD_TOO_LARGE",
		Message: "response or input exceeds MaxBytes", Category: CategoryInput, RequestID: requestID}
}

// fileRequest waits only on complete, direct 429 refusals. Keys do not make file routes replayable.
func (c *clientTransport) fileRequest(
	ctx context.Context, op, method string, query url.Values, body []byte, success int, limit int64,
) ([]byte, *ResponseMetadata, error) {
	ctx = context.WithValue(ctx, authAttemptsKey{}, &authAttempts{})
	retry, err := c.requestRetryPolicy(ctx)
	if err != nil {
		return nil, nil, fmt.Errorf("%s: %w", op, err)
	}
	key, err := requestIdempotencyKey(ctx, operationPolicy{})
	if err != nil {
		return nil, nil, fmt.Errorf("%s: %w", op, err)
	}
	requestID, err := requestIDFor(ctx)
	if err != nil {
		return nil, nil, fmt.Errorf("%s: %w", op, err)
	}
	if err := c.pace(ctx, op); err != nil {
		return nil, nil, fmt.Errorf("%s: %w", op, err)
	}
	var slept time.Duration
	for sent := 0; ; sent++ {
		raw, metadata, err := c.fileOnce(ctx, op, method, query, body, success, limit, requestID, key, sent)
		if err == nil {
			return raw, metadata, nil
		}
		e, ok := err.(*Error)
		if !ok || e.Status != 429 || e.cause != nil || e.redirected || c.disablePacing {
			return nil, nil, err
		}
		delay, allowed := retry.rateDelay(slept, e.retryHint)
		if !allowed {
			return nil, nil, err
		}
		start := time.Now()
		if cause := waitRetry(ctx, delay); cause != nil {
			e.cause = cause
			e.Retryable = false
			return nil, nil, e
		}
		slept += max(delay, time.Since(start))
	}
}

func (c *clientTransport) fileOnce(
	ctx context.Context, op, method string, query url.Values, body []byte, success int, limit int64,
	requestID, key string, sent int,
) (_ []byte, _ *ResponseMetadata, result error) {
	ctx, attempts := withAuthAttempts(ctx, sent)
	redirects := &redirectState{}
	defer func() {
		if e, ok := result.(*Error); ok {
			e.redirected = redirects.followed
			if method == http.MethodGet && e.Code == "NETWORK" && e.cause != nil {
				_, retryableStatus := classByStatus(e.Status)
				e.Retryable = ctx.Err() == nil &&
					(e.Status == 0 || e.Status == http.StatusOK || retryableStatus) &&
					(failedDial(e.cause) || ambiguousNetwork(e.cause))
			}
			// An unread receipt or redirected refusal cannot exclude storage of the upload.
			if method == http.MethodPost && !e.authFailure &&
				(e.cause != nil && !failedDial(e.cause) ||
					redirects.followed || requestMayHaveRun(e) || e.Status == http.StatusRequestTimeout ||
					e.Status >= 300 && e.Status < 400) {
				e.Retryable = false
			}
		}
	}()
	ctx = context.WithValue(ctx, redirectStateKey{}, redirects)
	req, err := http.NewRequestWithContext(ctx, method, c.baseURL+"/v1/"+op+"?"+query.Encode(), bytes.NewReader(body))
	if err != nil {
		// The op and the encoded query always parse, so the address is what did not.
		// The error names the option and holds no part of the address.
		return nil, nil, fmt.Errorf("%s: %w", op, errBaseURL)
	}
	contentType, accept := "", "application/octet-stream"
	if method == http.MethodPost {
		contentType, accept = "application/octet-stream", "application/json"
	}
	c.setRequestHeaders(req, requestID, key, sent, contentType, accept)
	resp, err := c.sendRequest(req, op, &requestID, redirects)
	if err != nil {
		return nil, nil, err
	}
	defer resp.Body.Close()
	rate := c.recordRate(op, resp.Header)
	readLimit := limit
	if resp.StatusCode != success {
		readLimit = fileResponseMaxBytes
	}
	raw, readErr := readFileResponse(resp, readLimit)
	// A download answered with its success status is document bytes; every refusal and
	// the upload's receipt are answers.
	if resp.StatusCode != success || method == http.MethodPost {
		if refused := c.observe(op, raw, readErr, resp.StatusCode); refused != nil {
			return nil, nil, refused
		}
	}
	// Download 2xx bodies are document bytes, including rejected or incomplete responses.
	if op == "knowledge.download" && resp.StatusCode >= 200 && resp.StatusCode < 300 &&
		(readErr != nil || resp.StatusCode != success) {
		raw = nil
	}
	if readErr != nil {
		e := fileReadError(op, resp, requestID, raw, readErr)
		return nil, nil, e
	}
	if resp.StatusCode != success {
		return nil, nil, fileResponseError(op, resp, raw, requestID)
	}
	return raw, responseMetadata(resp, requestID, rate, attempts.sent-1), nil
}

func fileResponseError(op string, resp *http.Response, raw []byte, requestID string) *Error {
	if redirectStatus(resp.StatusCode) {
		// Nothing of a redirect's body is read or shown.
		return errorFromResponse(op, resp.StatusCode, nil, requestID, resp.Header.Get("Retry-After"))
	}
	var envelope struct {
		Detail json.RawMessage `json:"detail"`
	}
	detail := raw
	valid := json.Unmarshal(raw, &envelope) == nil
	if valid && len(envelope.Detail) > 0 {
		detail = envelope.Detail
	}
	var fields errorDetail
	if valid && json.Unmarshal(detail, &fields) != nil {
		var text string
		valid = json.Unmarshal(detail, &text) == nil
	}
	if valid {
		return errorFromResponse(op, resp.StatusCode, raw, requestID, resp.Header.Get("Retry-After"))
	}
	e := errorFromResponse(op, resp.StatusCode, nil, requestID, resp.Header.Get("Retry-After"))
	if text := snippet(raw, 500); text != "" {
		e.Message = text
	}
	return e
}

var errFileTooLarge = errors.New("file response exceeds MaxBytes")

func readFileResponse(resp *http.Response, limit int64) ([]byte, error) {
	if resp.ContentLength > limit {
		return nil, errFileTooLarge
	}
	// MaxInt64 already bounds any addressable slice; avoid overflowing the sentinel count.
	count := limit
	if count < math.MaxInt64 {
		count++
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, count))
	if int64(len(raw)) > limit {
		return nil, errFileTooLarge
	}
	return raw, err
}

func fileReadError(op string, resp *http.Response, requestID string, raw []byte, cause error) *Error {
	if errors.Is(cause, errFileTooLarge) {
		e := fileSizeError(op, resp.StatusCode, requestID)
		e.cause = cause
		return e
	}
	// A partial JSON envelope cannot establish the server's refusal code.
	e := errorFromResponse(op, resp.StatusCode, nil, requestID, resp.Header.Get("Retry-After"))
	e.Code = "NETWORK"
	e.Category = CategoryDependency
	e.Message = cause.Error()
	if text := snippet(raw, 500); text != "" && !redirectStatus(resp.StatusCode) {
		e.Message += ": " + text
	}
	e.cause = cause
	e.Retryable = false
	return e
}
