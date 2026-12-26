// This benchmark entry point wraps existing application seams; it does not reason or run Tools.
package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/agentscope-ai/agentscope-go/v2/pkg/agentscope/message"
	"github.com/agentscope-ai/agentscope-go/v2/pkg/agentscope/model"
	"github.com/google/uuid"

	"github.com/open-cluster/oc-control-plane/internal/agent"
	"github.com/open-cluster/oc-control-plane/internal/app"
	"github.com/open-cluster/oc-control-plane/internal/config"
)

// The aggregate capture budget also bounds individual encoded observations.
const maxRecordBytes = maxCaptureBytes
const maxCaptureBytes = 8 * 1024 * 1024

type recorder struct {
	next    model.ChatModel
	base    http.RoundTripper
	out     io.Writer
	sources map[string][]string
	redact  *strings.Replacer
	mu      sync.Mutex
	seen    map[[sha256.Size]byte]bool
	written int
	failed  bool
}

func newRecorder(out io.Writer, sources []string, secrets ...string) *recorder {
	var replacements []string
	for _, secret := range secrets {
		if secret != "" {
			escaped, _ := json.Marshal(secret)
			replacements = append(replacements, string(escaped[1:len(escaped)-1]), "[redacted]")
		}
	}
	r := &recorder{
		out:     out,
		base:    http.DefaultTransport,
		sources: make(map[string][]string),
		redact:  strings.NewReplacer(replacements...),
		seen:    make(map[[sha256.Size]byte]bool),
	}
	for _, source := range sources {
		parsed, err := url.Parse(source)
		if err == nil && parsed.Host != "" && parsed.User == nil {
			origin := parsed.Scheme + "://" + parsed.Host
			r.sources[origin] = append(r.sources[origin], strings.TrimRight(parsed.Path, "/"))
		}
	}
	return r
}

func (r *recorder) record(value map[string]any) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.failed {
		return
	}
	encoded, err := json.Marshal(value)
	if err != nil || len(encoded) > maxRecordBytes {
		r.captureError()
		return
	}
	if value["kind"] == "observation" {
		fingerprint := sha256.Sum256(encoded)
		if r.seen[fingerprint] {
			return
		}
		r.seen[fingerprint] = true
	}
	encoded = append([]byte(r.redact.Replace(string(encoded))), '\n')
	if r.written+len(encoded) > maxCaptureBytes {
		r.captureError()
		return
	}
	n, err := r.out.Write(encoded)
	r.written += n
	if err != nil || n != len(encoded) {
		r.captureError()
	}
}

// Called with mu held. Capture failure never changes the forwarded provider input.
func (r *recorder) captureError() {
	r.failed = true
	_, _ = io.WriteString(r.out, "{\"kind\":\"capture_error\",\"error\":\"capture limit or write failure; evidence is incomplete\"}\n")
	_, _ = fmt.Fprintln(os.Stderr, "benchmark capture incomplete")
}

func (r *recorder) Unwrap() model.ChatModel { return r.next }

func (r *recorder) ContextSize() int { return model.ResolveContextSize(r.next, 0) }

func (r *recorder) ModelName() string {
	if named, ok := r.next.(model.ModelNamer); ok {
		return named.ModelName()
	}
	return ""
}

func (r *recorder) CountTokens(history []*message.Msg, tools []model.ToolSchema) int {
	return r.next.CountTokens(history, tools)
}

func (r *recorder) DisableThinkingOptions() []model.CallOption {
	if capable, ok := r.next.(model.ThinkingDisabler); ok {
		return capable.DisableThinkingOptions()
	}
	return nil
}

func (r *recorder) Chat(
	ctx context.Context, history []*message.Msg, options ...model.CallOption,
) (*model.ChatResponse, error) {
	r.recordToolResults(history)
	started := time.Now()
	result, err := r.next.Chat(ctx, history, options...)
	outcome := "incomplete"
	call := modelCall{}
	if result != nil {
		call.observe(*result, 0, false)
		if result.Error != nil {
			outcome = "failed"
		} else {
			outcome = "completed"
		}
	}
	if err != nil {
		outcome = "failed"
	}
	r.recordCall(ctx, started, time.Now(), call, false, outcome)
	return result, err
}

func (r *recorder) ChatStream(
	ctx context.Context, history []*message.Msg, options ...model.CallOption,
) (<-chan model.ChatResponse, error) {
	r.recordToolResults(history)
	started := time.Now()
	stream, err := r.next.ChatStream(ctx, history, options...)
	if err != nil || stream == nil {
		outcome := "failed"
		if errors.Is(err, model.ErrStreamNotSupported) {
			outcome = "unsupported"
		}
		r.recordCall(ctx, started, time.Now(), modelCall{}, true, outcome)
		return stream, err
	}
	out := make(chan model.ChatResponse)
	go func() {
		defer close(out)
		var call modelCall
		var finished time.Time
		outcome := "incomplete"
		defer func() {
			if finished.IsZero() {
				finished = time.Now()
			}
			r.recordCall(ctx, started, finished, call, true, outcome)
		}()
		for {
			select {
			case <-ctx.Done():
				return
			case chunk, ok := <-stream:
				if !ok {
					return
				}
				now := time.Now()
				call.observe(chunk, durationMs(now.Sub(started)), true)
				if chunk.Error != nil {
					finished, outcome = now, "failed"
				} else if chunk.IsLast {
					finished, outcome = now, "completed"
				}
				select {
				case <-ctx.Done():
					return
				case out <- chunk:
				}
			}
		}
	}()
	return out, nil
}

type modelCall struct {
	replyID   string
	firstText *float64
	usage     *model.ChatUsage
}

func (c *modelCall) observe(chunk model.ChatResponse, elapsed float64, streaming bool) {
	if chunk.ID != "" {
		c.replyID = chunk.ID
	}
	if chunk.Usage != nil {
		c.usage = chunk.Usage
	}
	if streaming && c.firstText == nil {
		for _, block := range chunk.Content {
			if text, ok := block.(message.TextBlock); ok && text.Text != "" {
				c.firstText = &elapsed
				break
			}
		}
	}
}

func durationMs(d time.Duration) float64 { return float64(d) / float64(time.Millisecond) }

func (r *recorder) recordCall(
	ctx context.Context, started, finished time.Time, call modelCall, streaming bool, outcome string,
) {
	if ctx.Err() != nil && outcome != "completed" && outcome != "failed" {
		outcome = "cancelled"
	}
	r.record(map[string]any{
		"kind":        "model_call",
		"replyId":     call.replyID,
		"startedAt":   started.UTC().Format(time.RFC3339Nano),
		"stream":      streaming,
		"firstTextMs": call.firstText,
		"finishedMs":  durationMs(finished.Sub(started)),
		"outcome":     outcome,
		"usage":       call.usage,
	})
}

func (r *recorder) recordToolResults(history []*message.Msg) {
	replies := make(map[string]string)
	for _, msg := range history {
		if msg == nil {
			continue
		}
		for _, block := range msg.Content {
			switch typed := block.(type) {
			case message.ToolCallBlock:
				replies[typed.ID] = msg.ID
			case message.ToolResultBlock:
				text := typed.GetOutputText()
				id := toolRunID(text, typed.State)
				if id == "" {
					continue
				}
				r.record(map[string]any{
					"kind":      "observation",
					"toolRunId": id,
					"replyId":   replies[typed.ID],
					"callId":    typed.ID,
					"tool":      typed.Name,
					"content":   text,
					"isError":   typed.State == message.ToolResultError,
				})
			}
		}
	}
}

func toolRunID(text string, state message.ToolResultState) string {
	if state != message.ToolResultSuccess && state != message.ToolResultError {
		return ""
	}
	var observation struct {
		ID uuid.UUID `json:"toolRunId"`
	}
	if json.Unmarshal([]byte(text), &observation) == nil && observation.ID != uuid.Nil {
		return observation.ID.String()
	}
	var id string
	switch state {
	case message.ToolResultSuccess:
		value, ok := strings.CutPrefix(text, "[Tool Run ")
		if !ok {
			return ""
		}
		id, _, _ = strings.Cut(value, "] ")
	case message.ToolResultError:
		value, ok := strings.CutPrefix(text, "The Integration Tool did not complete (Tool Run ")
		if !ok || !strings.HasSuffix(value, ")") {
			return ""
		}
		id = strings.TrimSuffix(value, ")")
	}
	if len(id) != 36 || uuid.Validate(id) != nil {
		return ""
	}
	return id
}

func (r *recorder) RoundTrip(request *http.Request) (*http.Response, error) {
	origin := request.URL.Scheme + "://" + request.URL.Host
	var allowed bool
	for _, prefix := range r.sources[origin] {
		path, matched := strings.CutPrefix(request.URL.Path, prefix)
		if matched && (path == "/api/v1/query" || path == "/api/v1/query_range" ||
			path == "/api/v1/label/__name__/values" || path == "/loki/api/v1/query_range" ||
			path == "/api/search" || strings.HasPrefix(path, "/api/v2/traces/")) {
			allowed = true
			break
		}
	}
	if !allowed || (request.Method != http.MethodGet && request.Method != http.MethodPost) {
		return r.base.RoundTrip(request)
	}
	parameters := make(url.Values)
	parameterError := ""
	if len(request.URL.RawQuery) > 16384 {
		parameterError = "request parameters exceed capture bound"
	} else {
		var err error
		parameters, err = url.ParseQuery(request.URL.RawQuery)
		if err != nil {
			parameterError = "request parameters could not be parsed"
		}
	}
	if request.Method == http.MethodPost {
		if request.GetBody == nil {
			parameterError = "request body copy unavailable"
		} else {
			body, err := request.GetBody()
			if err != nil {
				parameterError = "request body copy unavailable"
			} else {
				data, readErr := io.ReadAll(io.LimitReader(body, 16385))
				_ = body.Close()
				if readErr != nil || len(data) > 16384 {
					parameterError = "request parameters exceed capture bound"
				} else {
					form, parseErr := url.ParseQuery(string(data))
					if parseErr != nil {
						parameterError = "request parameters could not be parsed"
					} else {
						for key, values := range form {
							parameters[key] = append(parameters[key], values...)
						}
					}
				}
			}
		}
	}
	started := time.Now().UTC()
	response, err := r.base.RoundTrip(request)
	safeParameters := make(url.Values)
	for _, name := range []string{"query", "q", "match[]", "time", "start", "end", "limit", "direction", "step"} {
		if values := parameters[name]; len(values) > 0 {
			safeParameters[name] = values
		}
	}
	record := map[string]any{
		"kind":       "request",
		"method":     request.Method,
		"origin":     origin,
		"path":       request.URL.Path,
		"parameters": safeParameters,
		"startedAt":  started.Format(time.RFC3339Nano),
		"headersAt":  time.Now().UTC().Format(time.RFC3339Nano),
	}
	if response != nil {
		record["status"] = response.StatusCode
	}
	if err != nil {
		record["error"] = "source request failed"
	}
	if parameterError != "" {
		record["parameterError"] = parameterError
	}
	r.record(record)
	return response, err
}

func main() {
	if err := start(); err != nil {
		_, _ = fmt.Fprintln(os.Stderr, "benchmark application failed:", err)
		os.Exit(1)
	}
}

func start() error {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	cfg, err := config.Load(os.LookupEnv)
	if err != nil {
		return err
	}
	file, err := os.OpenFile(os.Getenv("OC_BENCH_CAPTURE_FILE"), os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0600)
	if err != nil {
		return fmt.Errorf("cannot open private benchmark capture")
	}
	defer file.Close()
	capture := newRecorder(file, []string{
		os.Getenv("PROMETHEUS_URL"),
		os.Getenv("LOKI_URL"),
		os.Getenv("TEMPO_URL"),
	}, cfg.ModelAPIKey)
	capture.next, err = agent.NewChatModel(ctx, cfg, "", 0)
	if err != nil {
		return err
	}
	http.DefaultTransport = capture
	return app.Run(ctx, cfg, os.Stderr, app.Options{
		Model: capture,
	})
}
