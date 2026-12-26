package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/agentscope-ai/agentscope-go/v2/pkg/agentscope/message"
	"github.com/agentscope-ai/agentscope-go/v2/pkg/agentscope/model"

	"github.com/open-cluster/oc-control-plane/internal/agent"
	"github.com/open-cluster/oc-control-plane/internal/config"
)

func TestRecorderForwardsTheNativeStreamBeforeTerminalFailure(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	native := &streamFixture{chunks: make(chan model.ChatResponse)}
	var output bytes.Buffer
	capture := newRecorder(&output, nil)
	capture.next = native
	wrapped := capture

	stream, err := wrapped.ChatStream(ctx, nil, model.WithMaxTokens(42))
	if err != nil {
		t.Fatal(err)
	}
	native.chunks <- model.ChatResponse{
		ID: "provider-reply",
		Content: []message.ContentBlock{
			message.ThinkingBlock{Type: "thinking", Thinking: "private-reasoning"},
			message.TextBlock{Type: "text", Text: "First public delta"},
		},
	}
	select {
	case first := <-stream:
		if first.IsLast || first.GetTextContent() != "First public delta" || native.maxTokens != 42 {
			t.Fatalf("first chunk or options changed: %+v", first)
		}
	case <-ctx.Done():
		t.Fatal("the recorder withheld the first chunk until stream completion")
	}
	failure := errors.New("private terminal error")
	native.chunks <- model.ChatResponse{Error: failure, Usage: &model.ChatUsage{InputTokens: 20}}
	close(native.chunks)
	if final := <-stream; final.Error != failure || final.Usage == nil || final.Usage.InputTokens != 20 {
		t.Fatalf("terminal error or usage changed: %+v", final)
	}
	if _, ok := <-stream; ok {
		t.Fatal("recorder did not close the completed stream")
	}
	if wrapped.Unwrap() != native || wrapped.CountTokens(nil, nil) != 123 ||
		model.ResolveContextSize(wrapped, 1) != 2345 || len(wrapped.DisableThinkingOptions()) != 1 {
		t.Fatal("native model capabilities changed")
	}
	var record struct {
		FirstTextMs *float64         `json:"firstTextMs"`
		FinishedMs  float64          `json:"finishedMs"`
		Outcome     string           `json:"outcome"`
		Usage       *model.ChatUsage `json:"usage"`
	}
	if err := json.Unmarshal(output.Bytes(), &record); err != nil {
		t.Fatal(err)
	}
	if record.FirstTextMs == nil || *record.FirstTextMs > record.FinishedMs ||
		record.Outcome != "failed" || record.Usage == nil || record.Usage.InputTokens != 20 {
		t.Fatalf("missing call timing, outcome or usage: %s", output.String())
	}
	for _, private := range []string{"private-reasoning", "private terminal error", "First public delta"} {
		if strings.Contains(output.String(), private) {
			t.Fatalf("model text was captured: %s", private)
		}
	}
}

func TestRecorderCancellationClosesAnUnreadStream(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	native := &streamFixture{chunks: make(chan model.ChatResponse)}
	capture := newRecorder(io.Discard, nil)
	capture.next = native
	stream, err := (capture).ChatStream(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	native.chunks <- model.ChatResponse{Content: []message.ContentBlock{message.TextBlock{Type: "text", Text: "partial"}}}
	cancel()
	timer := time.NewTimer(time.Second)
	defer timer.Stop()
	for {
		select {
		case _, ok := <-stream:
			if !ok {
				return
			}
		case <-timer.C:
			t.Fatal("recorder did not close its stream on cancellation")
		}
	}
}

func TestRecorderUsesProductionModelAndRetainsScopedToolResults(t *testing.T) {
	const id = "6c13cac9-6ca6-4dde-bc54-c8a22186d591"
	const observation = "[Tool Run " + id + "] prometheus_query {}\nCONTENT: {\"value\":\"0.02\"}\n"
	const failureID = "c9285db1-f69f-431c-bb9b-ba6305918c5a"
	const failure = "The Integration Tool did not complete (Tool Run " + failureID + ")"
	const secret = "model-secret"
	const query = "count(errors[60m])"
	wire := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/api/v1/query" {
			if err := r.ParseForm(); err != nil || r.Form.Get("query") != query {
				t.Error("source query changed")
			}
			_, _ = io.WriteString(w, `{"status":"success","data":{"value":"0.02"}}`)
			return
		}
		var request struct {
			Messages []struct {
				Role, Content string
			}
			Provider struct {
				ZDR            bool
				DataCollection string `json:"data_collection"`
			}
		}
		if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
			t.Error(err)
		}
		var toolTexts []string
		for _, msg := range request.Messages {
			if msg.Role == "tool" {
				toolTexts = append(toolTexts, msg.Content)
			}
		}
		if !request.Provider.ZDR || request.Provider.DataCollection != "deny" ||
			len(toolTexts) != 2 || toolTexts[0] != observation || toolTexts[1] != failure {
			t.Errorf("provider policy or Tool result changed: %+v", request)
		}
		_, _ = io.WriteString(w, `{"id":"generation-1","object":"chat.completion","created":1,"model":"z-ai/glm-5.1","choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":"done"}}]}`)
	}))
	defer wire.Close()

	var output bytes.Buffer
	capture := newRecorder(&output, []string{wire.URL}, secret)
	native, err := agent.NewChatModel(t.Context(), config.Config{
		ModelProvider: "openrouter",
		ModelName:     "z-ai/glm-5.1",
		ModelAPIKey:   secret,
	}, wire.URL, 0)
	if err != nil {
		t.Fatal(err)
	}
	capture.next = native

	request, err := http.NewRequestWithContext(t.Context(), http.MethodPost,
		wire.URL+"/api/v1/query", strings.NewReader("query=count%28errors%5B60m%5D%29&token=source-secret"))
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	request.Header.Set("Authorization", "Bearer source-secret")
	response, err := capture.RoundTrip(request)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()

	reply := message.AssistantMsg("operator", []message.ContentBlock{
		message.ThinkingBlock{Type: "thinking", Thinking: "private-reasoning"},
		message.ToolCallBlock{Type: "tool_call", ID: "read-ok", Name: "prometheus_query"},
		message.ToolCallBlock{Type: "tool_call", ID: "read-fail", Name: "prometheus_query"},
	})
	reply.ID = "native-reply"
	results := message.NewMsg("tools", message.RoleAssistant, []message.ContentBlock{
		message.ToolResultBlock{Type: "tool_result", ID: "read-ok", Name: "prometheus_query", Output: observation, State: message.ToolResultSuccess},
		message.ToolResultBlock{Type: "tool_result", ID: "read-fail", Name: "prometheus_query", Output: []message.ContentBlock{message.TextBlock{Type: "text", Text: failure}}, State: message.ToolResultError},
	})
	wrapped := capture
	for range 2 {
		if _, err := wrapped.Chat(t.Context(), []*message.Msg{reply, results}); err != nil {
			t.Fatal(err)
		}
	}
	data := output.String()
	for _, expected := range []string{id, failureID, "native-reply", "read-ok", "read-fail", query} {
		if !strings.Contains(data, expected) {
			t.Fatalf("capture missing %s: %s", expected, data)
		}
	}
	if strings.Count(data, "\"kind\":\"observation\"") != 2 {
		t.Fatalf("Tool results repeated across model inputs: %s", data)
	}
	for _, private := range []string{secret, "source-secret", "private-reasoning", "Authorization"} {
		if strings.Contains(data, private) {
			t.Fatalf("capture contains %s", private)
		}
	}
}

func TestCaptureLimitDoesNotChangeProviderInput(t *testing.T) {
	var output bytes.Buffer
	capture := newRecorder(&output, nil)
	native := &streamFixture{}
	capture.next = native
	text := "[Tool Run 6c13cac9-6ca6-4dde-bc54-c8a22186d591] prometheus_query {}\n" +
		strings.Repeat("x", maxRecordBytes)
	msg := message.NewMsg("tools", message.RoleAssistant, []message.ContentBlock{
		message.ToolResultBlock{Type: "tool_result", ID: "bounded", Output: text, State: message.ToolResultSuccess},
	})
	if _, err := (capture).Chat(t.Context(), []*message.Msg{msg}); err != nil {
		t.Fatal(err)
	}
	if native.history[0] != msg || !strings.Contains(output.String(), "\"kind\":\"capture_error\"") ||
		output.Len() > maxRecordBytes {
		t.Fatal("capture limit changed the provider input or was not reported")
	}
}

type streamFixture struct {
	chunks    chan model.ChatResponse
	maxTokens int
	history   []*message.Msg
}

func (m *streamFixture) Chat(_ context.Context, history []*message.Msg, _ ...model.CallOption) (*model.ChatResponse, error) {
	m.history = history
	return &model.ChatResponse{}, nil
}

func (m *streamFixture) ChatStream(_ context.Context, _ []*message.Msg, options ...model.CallOption) (<-chan model.ChatResponse, error) {
	var calls model.CallOptions
	for _, option := range options {
		option(&calls)
	}
	if calls.MaxTokens != nil {
		m.maxTokens = *calls.MaxTokens
	}
	return m.chunks, nil
}

func (*streamFixture) CountTokens([]*message.Msg, []model.ToolSchema) int { return 123 }
func (*streamFixture) ContextSize() int                                   { return 2345 }
func (*streamFixture) DisableThinkingOptions() []model.CallOption {
	return []model.CallOption{model.WithThinkingDisabled()}
}

func TestNativeJSONObservationCarriesRunIdentity(t *testing.T) {
	const id = "6c13cac9-6ca6-4dde-bc54-c8a22186d591"
	for _, state := range []message.ToolResultState{message.ToolResultSuccess, message.ToolResultError} {
		if got := toolRunID(`{"toolRunId":"`+id+`","summary":"proof"}`, state); got != id {
			t.Errorf("missing native id for %v", state)
		}
	}
}
