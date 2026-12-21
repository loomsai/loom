package loom

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"net/http/httptrace"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
	"unicode"

	fileatomic "github.com/natefinch/atomic"
	"golang.org/x/net/idna"
)

const credentialResponseLimit = 1 << 20

type storedSession struct {
	path, profile, server string
	http                  *http.Client
	now                   func() time.Time
	standardTransport     bool
}

type sessionEntry struct {
	Server       string  `json:"server"`
	AccessToken  string  `json:"access_token"`
	RefreshToken string  `json:"refresh_token"`
	ExpiresAt    float64 `json:"expires_at"`
	Session      string  `json:"session"`
	Marked       bool    `json:"marked"`
}

type credentialFile struct {
	fields   map[string]json.RawMessage
	profiles map[string]json.RawMessage
}

// readCredentialFile reads the credentials file at path. signIn is the sign-in command
// the error of a malformed file names.
func readCredentialFile(path, signIn string) (*credentialFile, error) {
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return &credentialFile{fields: make(map[string]json.RawMessage), profiles: make(map[string]json.RawMessage)}, nil
	}
	if err != nil {
		return nil, authUnavailable("cannot read credentials file", false)
	}
	data := &credentialFile{}
	if json.Unmarshal(raw, &data.fields) != nil || data.fields == nil ||
		json.Unmarshal(data.fields["profiles"], &data.profiles) != nil || data.profiles == nil {
		return nil, authInvalid("invalid credentials file; run `" + signIn + "` again")
	}
	return data, nil
}

// entry returns the session stored under profile and whether one is. signIn is the
// sign-in command the error of a malformed entry names.
func (d *credentialFile) entry(profile, signIn string) (sessionEntry, bool, error) {
	raw, present := d.profiles[profile]
	if !present {
		return sessionEntry{}, false, nil
	}
	var entry sessionEntry
	if json.Unmarshal(raw, &entry) != nil || entry.Server == "" || !validCredentialToken(entry.AccessToken) || entry.ExpiresAt <= 0 {
		return entry, true, authInvalid("invalid session credentials; run `" + signIn + "` again")
	}
	return entry, true, nil
}

func resolveCredentials(cfg Config, baseURL, path string) (string, string, *storedSession, error) {
	profile := strings.TrimSpace(cfg.Profile)
	key := firstNonBlank(cfg.APIKey, os.Getenv("LOOM_API_KEY"))
	if profile == "" && key != "" {
		return baseURL, key, nil, nil
	}
	explicit := profile != ""
	if !explicit {
		profile = firstNonBlank(os.Getenv("LOOM_PROFILE"), "default")
	}
	// The sign-in an error names: the profile, at the server the client holds. With
	// Config.Profile that is Config.BaseURL alone: the client takes the stored session's
	// server, whatever LOOM_BASE_URL says.
	server := baseURL
	if explicit {
		server = strings.TrimSpace(cfg.BaseURL)
	}
	signIn := loginCommand(profile, server)
	data, err := readCredentialFile(path, signIn)
	if err != nil {
		return baseURL, "", nil, err
	}
	entry, found, err := data.entry(profile, signIn)
	if err != nil {
		return baseURL, "", nil, err
	}
	if explicit && !found {
		return baseURL, "", nil, authInvalid("profile is not signed in; run `" + signIn + "`")
	}
	given := baseURL
	if explicit {
		if strings.TrimSpace(cfg.APIKey) != "" || cfg.BaseURL != "" && !sameCredentialServer(cfg.BaseURL, entry.Server) {
			return baseURL, "", nil, authInvalid("profile conflicts with explicit APIKey or BaseURL")
		}
		baseURL = entry.Server
	}
	if found && sameCredentialServer(baseURL, entry.Server) {
		if strings.Contains(server, "@") {
			// No session is taken for a given address that holds an "@": the client keeps
			// that address, and a call on it returns the address option's error.
			return server, "", nil, nil
		}
		u, _ := url.Parse(baseURL)
		u.RawQuery, u.ForceQuery = "", false
		baseURL = u.String()
		return baseURL, "", &storedSession{path: path, profile: profile, server: baseURL, now: time.Now}, nil
	}
	if explicit {
		// A refused stored server is not the client's address, so a call returns this
		// error and not the address option's.
		return given, "", nil, authInvalid("invalid profile server")
	}
	return baseURL, "", nil, nil
}

func credentialOrigin(raw string) (string, error) {
	u, err := url.Parse(raw)
	if err != nil || u == nil || u.User != nil || u.Hostname() == "" ||
		(u.Scheme != "http" && u.Scheme != "https") || u.Fragment != "" {
		return "", authInvalid("invalid session server URL")
	}
	host := strings.ToLower(u.Hostname())
	if !strings.Contains(host, ":") {
		host, err = idna.Lookup.ToASCII(host)
		if err != nil {
			return "", authInvalid("invalid session server hostname")
		}
	}
	port := u.Port()
	if port == "" {
		port = map[string]string{"http": "80", "https": "443"}[u.Scheme]
	}
	number, err := strconv.Atoi(port)
	if err != nil || number <= 0 || number > 65535 {
		return "", authInvalid("invalid session server port")
	}
	return u.Scheme + "://" + net.JoinHostPort(host, strconv.Itoa(number)), nil
}

func sameCredentialServer(a, b string) bool {
	originA, errA := credentialOrigin(a)
	originB, errB := credentialOrigin(b)
	u, _ := url.Parse(a)
	v, _ := url.Parse(b)
	return errA == nil && errB == nil && originA == originB &&
		strings.TrimRight(u.EscapedPath(), "/") == strings.TrimRight(v.EscapedPath(), "/")
}

// signIn returns the sign-in command an error of the session names: its profile at
// its server.
func (s *storedSession) signIn() string { return loginCommand(s.profile, s.server) }

func (s *storedSession) read() (*credentialFile, sessionEntry, error) {
	signIn := s.signIn()
	data, err := readCredentialFile(s.path, signIn)
	if err != nil {
		return nil, sessionEntry{}, err
	}
	entry, found, err := data.entry(s.profile, signIn)
	if err != nil {
		return nil, entry, err
	}
	if !found || !sameCredentialServer(entry.Server, s.server) {
		return nil, entry, authInvalid("profile is missing or changed server; run `" + signIn + "`")
	}
	if !validCredentialToken(entry.RefreshToken) {
		return data, entry, authInvalid("session has no usable refresh token; run `" + signIn + "`")
	}
	return data, entry, nil
}

func (s *storedSession) usable(entry sessionEntry, refused string) bool {
	return entry.ExpiresAt > float64(s.now().UnixNano())/1e9+60 && entry.AccessToken != refused
}

func (s *storedSession) token(ctx context.Context, refused string) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	data, entry, err := s.read()
	if err != nil && data == nil {
		return "", err
	}
	if err == nil && s.usable(entry, refused) {
		return entry.AccessToken, nil
	}
	// An empty refresh token can belong to an exchange still holding the lock.
	// Wait for that owner and reread; never use its old access token.
	type result struct {
		token string
		err   error
	}
	done := make(chan result, 1)
	// Once exchange starts, the worker must save its rotating token even if
	// this caller leaves. Lock and discovery still observe the caller's context.
	go func() {
		token, err := s.refresh(ctx, refused)
		done <- result{token, err}
	}()
	select {
	case <-ctx.Done():
		return "", ctx.Err()
	case answer := <-done:
		if err := ctx.Err(); err != nil {
			return "", err
		}
		var failure *Error
		if errors.As(answer.err, &failure) && failure.Code == "AUTH_UNAVAILABLE" &&
			!failure.authTerminal {
			data, latest, readErr := s.read()
			if readErr != nil {
				// The owner can still be exchanging while this caller's
				// lock wait expires. Preserve the retryable wait failure.
				if data != nil && latest.RefreshToken == "" {
					return "", answer.err
				}
				return "", readErr
			}
			if latest.AccessToken != refused && latest.ExpiresAt > float64(s.now().UnixNano())/1e9 {
				return latest.AccessToken, nil
			}
		}
		return answer.token, answer.err
	}
}

func (s *storedSession) refresh(ctx context.Context, refused string) (string, error) {
	lock, err := acquireCredentialLock(ctx, filepath.Dir(s.path))
	if err != nil {
		return "", err
	}
	defer lock.close()
	data, entry, err := s.read()
	if err != nil {
		return "", err
	}
	if s.usable(entry, refused) {
		return entry.AccessToken, nil
	}
	if err := lock.reserve(ctx); err != nil {
		return "", err
	}
	deadline := time.Now().Add(90 * time.Second)
	discoveryCtx, cancel := context.WithDeadline(ctx, deadline)
	endpoint, err := s.discover(discoveryCtx)
	cancel()
	if err != nil {
		return "", err
	}
	if err := ctx.Err(); err != nil {
		return "", err
	}
	if err := lock.validate(); err != nil {
		return "", err
	}
	if err := ctx.Err(); err != nil {
		return "", err
	}
	var fields map[string]json.RawMessage
	if json.Unmarshal(data.profiles[s.profile], &fields) != nil {
		return "", authUnavailable("cannot update session credentials", false)
	}
	// A response can be lost after rotation. Remove the old secret before
	// sending so another caller cannot replay it, even after this process exits.
	fields["refresh_token"] = json.RawMessage(`""`)
	data.profiles[s.profile], _ = json.Marshal(fields)
	if err := s.write(data, lock); err != nil {
		return "", err
	}
	exchangeCtx, cancel := context.WithDeadline(context.WithoutCancel(ctx), deadline)
	defer cancel()
	exchangedAt := s.now().Unix()
	tokens, marked, err := s.exchange(exchangeCtx, endpoint, entry)
	if err != nil {
		var failure *Error
		if errors.As(err, &failure) && failure.authForget {
			delete(data.profiles, s.profile)
			if writeErr := s.write(data, lock); writeErr != nil {
				return "", writeErr
			}
		} else if failure != nil && failure.authUnspent {
			fields["refresh_token"], _ = json.Marshal(entry.RefreshToken)
			data.profiles[s.profile], _ = json.Marshal(fields)
			if writeErr := s.write(data, lock); writeErr != nil {
				return "", writeErr
			}
		}
		return "", err
	}
	for name, value := range map[string]any{
		"access_token": tokens.AccessToken, "refresh_token": tokens.RefreshToken,
		"expires_at": exchangedAt + tokens.ExpiresIn, "marked": entry.Marked || marked,
	} {
		fields[name], _ = json.Marshal(value)
	}
	data.profiles[s.profile], _ = json.Marshal(fields)
	if err := s.write(data, lock); err != nil {
		return "", err
	}
	return tokens.AccessToken, nil
}

func (s *storedSession) discover(ctx context.Context) (string, error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	// Base paths belong to the selected server, not to the well-known origin.
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, strings.TrimRight(s.server, "/")+"/.well-known/oauth-authorization-server", nil)
	if err != nil {
		return "", authInvalid("invalid discovery URL")
	}
	resp, err := s.http.Do(req)
	if err != nil {
		failure := authUnavailable("cannot discover session endpoints", true)
		failure.cause = credentialRequestCause(err)
		return "", failure
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, credentialResponseLimit+1))
	if err != nil || len(raw) > credentialResponseLimit {
		failure := authUnavailable("invalid session discovery response", true)
		failure.cause = err
		return "", failure
	}
	var meta map[string]json.RawMessage
	if json.Unmarshal(raw, &meta) != nil {
		return "", authUnavailable("invalid session discovery response", true)
	}
	var handedTo string
	_ = json.Unmarshal(meta["authorization_server"], &handedTo)
	if resp.StatusCode == 404 && handedTo != "" {
		return strings.TrimRight(s.server, "/") + "/oauth/token", nil
	}
	if resp.StatusCode != 200 || len(meta["device_authorization_endpoint"]) == 0 {
		return "", authUnavailable("server has no session discovery; retry later", true)
	}
	origin, originErr := credentialOrigin(s.server)
	var tokenEndpoint string
	for _, name := range []string{"device_authorization_endpoint", "token_endpoint", "revocation_endpoint"} {
		var endpoint string
		if json.Unmarshal(meta[name], &endpoint) != nil {
			return "", authInvalid("invalid session discovery endpoint")
		}
		endpointOrigin, err := credentialOrigin(endpoint)
		if originErr != nil || err != nil || origin != endpointOrigin {
			return "", authInvalid("session discovery endpoint changed origin")
		}
		if name == "token_endpoint" {
			tokenEndpoint = endpoint
		}
	}
	return tokenEndpoint, nil
}

type refreshedTokens struct {
	AccessToken, RefreshToken string
	ExpiresIn                 int64
}

func (s *storedSession) exchange(ctx context.Context, endpoint string, entry sessionEntry) (refreshedTokens, bool, error) {
	ctx, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	form := url.Values{"grant_type": {"refresh_token"}, "refresh_token": {entry.RefreshToken}, "client_id": {"loom-cli"}}
	for attempt := 0; attempt < 2; attempt++ {
		var connected atomic.Bool
		trace := &httptrace.ClientTrace{GotConn: func(httptrace.GotConnInfo) { connected.Store(true) }}
		req, err := http.NewRequestWithContext(httptrace.WithClientTrace(ctx, trace), http.MethodPost, endpoint, strings.NewReader(form.Encode()))
		if err != nil {
			return refreshedTokens{}, false, authInvalid("invalid session token endpoint")
		}
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		resp, err := s.http.Do(req)
		if err != nil {
			// Only the standard transport's failed dial proves this rotating
			// token was not spent. A custom transport can hide its sends.
			notSent := s.standardTransport && !connected.Load() && failedDial(err)
			if attempt == 0 && notSent && ctx.Err() == nil {
				continue
			}
			failure := authUnavailable("session exchange failed; run `"+s.signIn()+"` if it persists", notSent)
			failure.authUnspent = notSent
			failure.cause = credentialRequestCause(err)
			return refreshedTokens{}, false, failure
		}
		return s.exchangeResponse(resp, entry)
	}
	panic("unreachable refresh retry")
}

func (s *storedSession) exchangeResponse(resp *http.Response, entry sessionEntry) (refreshedTokens, bool, error) {
	defer resp.Body.Close()
	_, marked := resp.Header[http.CanonicalHeaderKey("Loom-Sessions")]
	if entry.Marked && resp.StatusCode >= 400 && resp.StatusCode < 500 && !marked {
		// A previous build cannot consume a session token it does not recognize.
		failure := authUnavailable("server build predates this session; retry or run `"+s.signIn()+"` if it persists", true)
		failure.authUnspent = true
		return refreshedTokens{}, false, failure
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, credentialResponseLimit+1))
	if err != nil || len(raw) > credentialResponseLimit {
		failure := authUnavailable("session exchange response is incomplete", false)
		failure.cause = err
		return refreshedTokens{}, false, failure
	}
	var fields map[string]json.RawMessage
	_ = json.Unmarshal(raw, &fields)
	var code string
	_ = json.Unmarshal(fields["error"], &code)
	if resp.StatusCode == 400 && code == "invalid_grant" {
		err := authInvalid("session ended; run `" + s.signIn() + "`")
		err.authForget = true
		return refreshedTokens{}, false, err
	}
	if resp.StatusCode != 200 {
		if resp.StatusCode == 403 && marked && code == "access_denied" {
			// The server refuses this before it spends the token, and refuses a new
			// sign-in too: the token is put back and the error names no sign-in.
			reason := code
			var description string
			if json.Unmarshal(fields["error_description"], &description) == nil && description != "" {
				reason = description
			}
			failure := authInvalid("session renewal was refused: " + reason)
			failure.authUnspent = true
			return refreshedTokens{}, false, failure
		}
		if resp.StatusCode == 401 || resp.StatusCode == 403 {
			return refreshedTokens{}, false, authInvalid("session was refused; run `" + s.signIn() + "`")
		}
		// A proxy's 503 does not establish whether the token was spent.
		unspent := resp.StatusCode == 503 && marked && code == "temporarily_unavailable"
		failure := authUnavailable("session exchange was unavailable", unspent)
		failure.authUnspent = unspent
		return refreshedTokens{}, false, failure
	}
	tokens := refreshedTokens{ExpiresIn: 3600}
	if json.Unmarshal(fields["access_token"], &tokens.AccessToken) != nil ||
		json.Unmarshal(fields["refresh_token"], &tokens.RefreshToken) != nil ||
		!validCredentialToken(tokens.AccessToken) || !validCredentialToken(tokens.RefreshToken) {
		return refreshedTokens{}, false, authUnavailable("session exchange returned invalid tokens", false)
	}
	if raw, ok := fields["expires_in"]; ok && (string(raw) == "null" || json.Unmarshal(raw, &tokens.ExpiresIn) != nil) {
		return refreshedTokens{}, false, authUnavailable("session exchange returned invalid expiry", false)
	}
	if tokens.ExpiresIn <= 0 || tokens.ExpiresIn > math.MaxInt64-s.now().Unix() {
		return refreshedTokens{}, false, authUnavailable("session exchange returned invalid expiry", false)
	}
	return tokens, marked, nil
}

func validCredentialToken(token string) bool {
	return token != "" && strings.IndexFunc(token, func(r rune) bool { return r <= ' ' || r == 127 }) == -1
}

func credentialRequestCause(err error) error {
	// The cause names the endpoint by scheme, host, port and path.
	err = shownRequestError(err)
	// Older net/http timeout errors do not match context.DeadlineExceeded.
	var timeout net.Error
	if errors.As(err, &timeout) && timeout.Timeout() {
		return errors.Join(err, context.DeadlineExceeded)
	}
	return err
}

func (s *storedSession) write(data *credentialFile, lock *credentialLock) error {
	data.fields["profiles"], _ = json.Marshal(data.profiles)
	raw, err := json.MarshalIndent(data.fields, "", "  ")
	if err != nil {
		return authUnavailable("cannot encode credentials", false)
	}
	mode := os.FileMode(0600)
	if info, err := os.Stat(s.path); err == nil {
		mode &= info.Mode().Perm()
	} else if !errors.Is(err, os.ErrNotExist) {
		return authUnavailable("cannot inspect credentials permissions", false)
	}
	tmp, err := os.CreateTemp(filepath.Dir(s.path), ".credentials-")
	if err != nil {
		return authUnavailable("cannot prepare credentials replacement", false)
	}
	defer os.Remove(tmp.Name())
	defer tmp.Close()
	if err = tmp.Chmod(mode); err == nil {
		_, err = tmp.Write(raw)
	}
	if err == nil {
		err = tmp.Sync()
	}
	if closeErr := tmp.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return authUnavailable("cannot prepare credentials replacement", false)
	}
	if err := lock.validate(); err != nil {
		return err
	}
	if err := fileatomic.ReplaceFile(tmp.Name(), s.path); err != nil {
		return authUnavailable("cannot persist refreshed credentials; run `"+s.signIn()+"`", false)
	}
	return nil
}

// shellBare holds the characters a POSIX shell reads as themselves in a bare word.
const shellBare = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_@%+=:,./-"

// loginCommand returns the `loom login` that signs profile in at server, as an error
// names it: loom login --server <address> --profile <profile>, the line the Python and
// TypeScript clients write for the same words. A POSIX shell splits it back into those
// words. A value that begins with "-" is joined to its option by "=": as a word of its
// own a parser reads it as an option. A character that is not printable is written as
// its escape. The profile is always named: the shell that runs the line need not hold
// this process's LOOM_PROFILE. An empty server is a client that holds none, and the
// line names the profile alone. The server is shown by shownAddress, so the line names
// a host outside ASCII in the ASCII form this client connects to, and by
// serverURLPlaceholder when it is no http or https URL: no call is sent to such an
// address, and no error holds a part of it.
func loginCommand(profile, server string) string {
	words := []string{"loom", "login"}
	option := func(flag, value string) {
		if strings.HasPrefix(value, "-") {
			words = append(words, flag+"="+value)
			return
		}
		words = append(words, flag, value)
	}
	if server != "" {
		shown := serverURLPlaceholder
		if u, err := url.Parse(server); err == nil && (u.Scheme == "http" || u.Scheme == "https") {
			shown = shownAddress(server)
		}
		option("--server", shown)
	}
	option("--profile", profile)
	for i, word := range words {
		// A word that is empty or holds any other character goes between single quotes.
		if word == "" || strings.Trim(word, shellBare) != "" {
			words[i] = "'" + strings.ReplaceAll(word, "'", `'"'"'`) + "'"
		}
	}
	var line strings.Builder
	// A byte that is no UTF-8 is read as U+FFFD, so the line is valid UTF-8.
	for _, r := range strings.Join(words, " ") {
		switch {
		case unicode.IsPrint(r):
			line.WriteRune(r)
		case r == '\n':
			line.WriteString(`\n`)
		case r == '\r':
			line.WriteString(`\r`)
		case r == '\t':
			line.WriteString(`\t`)
		case r < 0x100:
			fmt.Fprintf(&line, `\x%02x`, r)
		case r < 0x10000:
			fmt.Fprintf(&line, `\u%04x`, r)
		default:
			fmt.Fprintf(&line, `\U%08x`, r)
		}
	}
	return line.String()
}

func authInvalid(message string) *Error {
	return &Error{Status: 401, Code: "AUTH_INVALID", Category: CategoryAuth, Message: message, authTerminal: true}
}

func authUnavailable(message string, retryable bool) *Error {
	return &Error{Status: 503, Code: "AUTH_UNAVAILABLE", Category: CategoryDependency, Message: message,
		Retryable: retryable, authTerminal: !retryable}
}
