import { describe, expect, it, vi, afterEach } from "vitest";
import { createLiveClient, createSseFrameSplitter, parseSseFrame } from "./client";
import type { RunEvent, TransportErrorEvent } from "../contracts/transport";

afterEach(() => {
  vi.unstubAllGlobals();
  delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
});

describe("live client availability", () => {
  it("is unavailable without a bootstrap token (dev/preview)", () => {
    const client = createLiveClient();
    expect(client.available).toBe(false);
  });

  it("never exposes the token and sends it via header only", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-1",
      version: "0.1.0",
    };
    const seen: { url: string; headers: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        seen.push({ url, headers: init?.headers });
        return {
          ok: true,
          json: async () => ({ run_id: "run-1", accepted: true, reason: "" }),
        } as Response;
      }),
    );
    const client = createLiveClient();
    expect(client.available).toBe(true);
    // Token must not be serializable/leaked via the client surface.
    expect(JSON.stringify(client)).not.toContain("secret-token");
    await client.startRun({
      input_text: "hello",
      source_mode: "personal_vault",
      app_language: "en",
      staging_language: "en",
      audit_language: "en",
    });
    expect(seen).toHaveLength(1);
    expect(seen[0].url).not.toContain("secret-token");
    expect(
      (seen[0].headers as Record<string, string>)["X-LAE-Token"],
    ).toBe("secret-token");
  });

  it("enforces exact wire contract and mandatory run_id in approve", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-1",
      version: "0.1.0",
    };
    const seen: { url: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        seen.push({ url, body: JSON.parse(init?.body as string) });
        return {
          ok: true,
          json: async () => ({ proposal_hash: "h-123", approved: true, reason: "explicit UI decision" }),
        } as Response;
      }),
    );
    const client = createLiveClient();
    const res = await client.approve({
      proposal_hash: "h-123",
      query_unit_id: "qu-1",
      decision: "approve",
      run_id: "run-abc",
      proposal_action: "CREATE",
    });
    expect(res.approved).toBe(true);
    expect(seen).toHaveLength(1);
    expect(seen[0].url).toBe("/api/approve");
    expect(seen[0].body).toEqual({
      proposal_hash: "h-123",
      query_unit_id: "qu-1",
      decision: "approve",
      run_id: "run-abc",
      proposal_action: "CREATE",
    });
  });

  it("enforces exact wire contract and mandatory run_id in acceptProposal", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-1",
      version: "0.1.0",
    };
    const seen: { url: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        seen.push({ url, body: JSON.parse(init?.body as string) });
        return {
          ok: true,
          json: async () => ({ accepted: true, action: "NEEDS_REVIEW", run_id: "run-xyz", proposal_hash: "h-456" }),
        } as Response;
      }),
    );
    const client = createLiveClient();
    const res = await client.acceptProposal({
      proposal_hash: "h-456",
      run_id: "run-xyz",
      proposal_action: "NEEDS_REVIEW",
    });
    expect(res.accepted).toBe(true);
    expect(seen).toHaveLength(1);
    expect(seen[0].url).toBe("/api/run/accept");
    expect(seen[0].body).toEqual({
      proposal_hash: "h-456",
      run_id: "run-xyz",
      proposal_action: "NEEDS_REVIEW",
    });
  });

  it("propagates error messages on HTTP 400 or 409 failures", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-1",
      version: "0.1.0",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        return {
          ok: false,
          status: 409,
          json: async () => ({ error: { kind: "conflict", message: "run_id does not match the pending review run" } }),
        } as Response;
      }),
    );
    const client = createLiveClient();
    await expect(
      client.acceptProposal({
        proposal_hash: "h-456",
        run_id: "wrong-run-id",
      }),
    ).rejects.toThrow("conflict");
  });

  it("supports resumed_from_run_id in startRun and fixPausedRun", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-1",
      version: "0.1.0",
    };
    const calls: { url: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url, body: init?.body ? JSON.parse(init.body as string) : null });
        if (url === "/api/run") {
          return {
            ok: true,
            json: async () => ({
              run_id: "run-2",
              accepted: true,
              reason: "",
              resumed_from_run_id: "run-1",
            }),
          } as Response;
        }
        if (url === "/api/run/fix") {
          return {
            ok: true,
            json: async () => ({
              run_id: "run-3",
              accepted: true,
              reason: "",
              resumed_from_run_id: "run-2",
            }),
          } as Response;
        }
        if (url === "/api/run/stop") {
          return {
            ok: true,
            json: async () => ({
              stopped: true,
              run_id: "run-3",
            }),
          } as Response;
        }
        return { ok: true, json: async () => ({}) } as Response;
      }),
    );

    const client = createLiveClient();
    const runRes = await client.startRun({
      input_text: "Observation: valid text here.",
      source_mode: "examples",
      app_language: "en",
      staging_language: "en",
      audit_language: "en",
      resumed_from_run_id: "run-1",
    });
    expect(runRes.run_id).toBe("run-2");
    expect(runRes.resumed_from_run_id).toBe("run-1");
    expect(calls[0].body).toEqual({
      input_text: "Observation: valid text here.",
      source_mode: "examples",
      app_language: "en",
      staging_language: "en",
      audit_language: "en",
      resumed_from_run_id: "run-1",
    });

    const fixRes = await client.fixPausedRun({
      run_id: "run-2",
      input_text: "Observation: corrected text.",
    });
    expect(fixRes.run_id).toBe("run-3");
    expect(fixRes.resumed_from_run_id).toBe("run-2");
    expect(calls[1].body).toEqual({
      run_id: "run-2",
      input_text: "Observation: corrected text.",
    });

    const stopRes = await client.stopPausedRun("run-3");
    expect(stopRes.stopped).toBe(true);
    expect(stopRes.run_id).toBe("run-3");
    expect(calls[2].body).toEqual({
      run_id: "run-3",
    });
  });

  it("enforces wire contract and includes approval_id in decideVaultSync", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-1",
      version: "0.1.0",
    };
    const seen: { url: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        seen.push({ url, body: JSON.parse(init?.body as string) });
        return {
          ok: true,
          json: async () => ({
            status: "ok",
            run_id: "run-sync-1",
            vault_id: "vault-1",
            decision: "approve",
            ticket_id: "ticket-1",
          }),
        } as Response;
      }),
    );
    const client = createLiveClient();
    const res = await client.decideVaultSync({
      run_id: "run-sync-1",
      vault_id: "vault-1",
      decision: "approve",
      approval_id: "appr-sync-123",
    });
    expect(res.status).toBe("ok");
    expect(res.ticket_id).toBe("ticket-1");
    expect(seen).toHaveLength(1);
    expect(seen[0].url).toBe("/api/vault/sync/decide");
    expect(seen[0].body).toEqual({
      run_id: "run-sync-1",
      vault_id: "vault-1",
      decision: "approve",
      approval_id: "appr-sync-123",
    });
  });

  it("enforces wire contract and includes approval_id in decideVaultSync for reject decision", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-1",
      version: "0.1.0",
    };
    const seen: { url: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        seen.push({ url, body: JSON.parse(init?.body as string) });
        return {
          ok: true,
          json: async () => ({
            status: "ok",
            run_id: "run-sync-2",
            vault_id: "vault-2",
            decision: "reject",
            ticket_id: null,
          }),
        } as Response;
      }),
    );
    const client = createLiveClient();
    const res = await client.decideVaultSync({
      run_id: "run-sync-2",
      vault_id: "vault-2",
      decision: "reject",
      approval_id: "appr-sync-456",
    });
    expect(res.status).toBe("ok");
    expect(res.decision).toBe("reject");
    expect(res.ticket_id).toBeNull();
    expect(seen).toHaveLength(1);
    expect(seen[0].url).toBe("/api/vault/sync/decide");
    expect(seen[0].body).toEqual({
      run_id: "run-sync-2",
      vault_id: "vault-2",
      decision: "reject",
      approval_id: "appr-sync-456",
    });
  });
});

function createSseResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  const queue = chunks.map((c) => encoder.encode(c));
  let closed = false;
  return {
    ok: true,
    body: {
      getReader: () => ({
        read: async () => {
          if (closed || queue.length === 0) {
            return { done: true as const, value: undefined };
          }
          return { done: false as const, value: queue.shift()! };
        },
        cancel: async () => {
          closed = true;
        },
      }),
    } as unknown as ReadableStream<Uint8Array>,
  } as Response;
}

describe("SSE transport eviction and replay provenance", () => {
  it("parseSseFrame parses event: error transport_eviction separately from RunEvents", () => {
    const frame = [
      "event: error",
      'data: {"error": "transport_eviction", "cursor": 4, "min_seq": 10, "total_evicted": 9}',
    ].join("\n");

    const parsed = parseSseFrame(frame);
    expect(parsed).toEqual({
      type: "transport_error",
      error: {
        error: "transport_eviction",
        cursor: 4,
        min_seq: 10,
        total_evicted: 9,
      },
    });
  });

  it("parseSseFrame handles malformed error payloads without forwarding as RunEvents", () => {
    const malformedJson = parseSseFrame("event: error\ndata: {not-json");
    expect(malformedJson).toEqual({
      type: "transport_error",
      error: { error: "transport_error", detail: "malformed_error_payload" },
    });

    const missingNumericFields = parseSseFrame(
      'event: error\ndata: {"error": "transport_eviction", "cursor": "bad"}',
    );
    expect(missingNumericFields).toEqual({
      type: "transport_error",
      error: { error: "transport_error", detail: "malformed_transport_eviction_payload" },
    });

    const genericErr = parseSseFrame('event: error\ndata: {"error": "stream_reset"}');
    expect(genericErr).toEqual({
      type: "transport_error",
      error: { error: "transport_error", detail: "stream_reset" },
    });
  });

  it("parseSseFrame distinguishes event: replay from event: message and strips spoofed wire replayed flags", () => {
    const basePayload = {
      seq: 7,
      run_seq: 4,
      kind: "status",
      run_id: "run-p4",
      stage: "retrieval",
      operation: "candidate_retrieval",
      query_unit_id: "qu-1",
      phase: "completed",
      message: "done",
      timestamp: "2026-01-01T00:00:05+00:00",
    };

    const replayed = parseSseFrame(`id: 7\nevent: replay\ndata: ${JSON.stringify(basePayload)}`);
    expect(replayed.type).toBe("event");
    if (replayed.type === "event") {
      expect(replayed.replayed).toBe(true);
      expect(replayed.event.replayed).toBe(true);
      expect(replayed.event.seq).toBe(7);
      expect(replayed.event.run_seq).toBe(4);
      expect(replayed.event.timestamp).toBe("2026-01-01T00:00:05+00:00");
      expect(replayed.event.query_unit_id).toBe("qu-1");
    }

    const liveSpoofed = parseSseFrame(
      `id: 8\nevent: message\ndata: ${JSON.stringify({ ...basePayload, seq: 8, replayed: true })}`,
    );
    expect(liveSpoofed.type).toBe("event");
    if (liveSpoofed.type === "event") {
      expect(liveSpoofed.replayed).toBe(false);
      expect(liveSpoofed.event.replayed).toBeUndefined();
      expect(liveSpoofed.event.seq).toBe(8);
    }

    // Frames omitting event: default to live message
    const implicitLive = parseSseFrame(`data: ${JSON.stringify({ ...basePayload, seq: 9 })}`);
    expect(implicitLive.type).toBe("event");
    if (implicitLive.type === "event") {
      expect(implicitLive.replayed).toBe(false);
      expect(implicitLive.event.replayed).toBeUndefined();
    }

    // Unknown custom event types must not dispatch or receive replayed_stream
    expect(parseSseFrame(`event: unknown_meta\ndata: ${JSON.stringify(basePayload)}`)).toEqual({
      type: "ignore",
    });
    expect(parseSseFrame(": keepalive")).toEqual({ type: "ignore" });
  });

  it("streamEvents propagates transport_eviction, never invokes onEvent for errors, and terminates stream cleanly", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-1",
      version: "0.1.0",
    };
    const sseChunks = [
      'id: 1\nevent: replay\ndata: {"seq":1,"run_seq":1,"kind":"run_started","run_id":"run-evict","stage":"input","message":"started","timestamp":"2026-01-01T00:00:01Z"}\n\n',
      'event: error\ndata: {"error":"transport_eviction","cursor":1,"min_seq":5,"total_evicted":4}\n\n',
      'id: 5\nevent: message\ndata: {"seq":5,"run_seq":5,"kind":"status","run_id":"run-evict","stage":"retrieval","message":"after","timestamp":"2026-01-01T00:00:05Z"}\n\n',
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => createSseResponse(sseChunks)),
    );

    const events: RunEvent[] = [];
    const errors: string[] = [];
    const transportErrors: TransportErrorEvent[] = [];
    const client = createLiveClient();

    client.streamEvents(
      (ev) => events.push(ev),
      (msg) => errors.push(msg),
      (err) => transportErrors.push(err),
    );

    await vi.waitFor(() => {
      expect(transportErrors).toHaveLength(1);
    });
    // Allow microtasks to settle to ensure stream terminated cleanly after eviction
    await Promise.resolve();

    expect(events).toHaveLength(1);
    expect(events[0].kind).toBe("run_started");
    expect(events[0].replayed).toBe(true);
    expect(errors).toEqual(["transport_eviction"]);
    expect(transportErrors[0]).toEqual({
      error: "transport_eviction",
      cursor: 1,
      min_seq: 5,
      total_evicted: 4,
    });
  });

  it("streamEvents delivers replay and live frames with identical payloads, malformed errors, and duplicate seqs accurately", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-1",
      version: "0.1.0",
    };
    const sameSemantic = {
      kind: "status",
      run_id: "run-dup",
      stage: "retrieval",
      operation: "query_preparation",
      query_unit_id: "qu-1",
      phase: "completed",
      message: "prepared",
      timestamp: "2026-01-01T00:00:02Z",
    };
    const sseChunks = [
      `id: 2\nevent: replay\ndata: ${JSON.stringify({ ...sameSemantic, seq: 2, run_seq: 2 })}\n\n`,
      // Duplicate delivery of seq 2 as replay: preserves identity without corrupting sequence
      `id: 2\nevent: replay\ndata: ${JSON.stringify({ ...sameSemantic, seq: 2, run_seq: 2 })}\n\n`,
      // Malformed error frame must notify error handlers and never pass into onEvent
      "event: error\ndata: {bad-json}\n\n",
      // Live frame with identical semantic payload
      `id: 3\nevent: message\ndata: ${JSON.stringify({ ...sameSemantic, seq: 3, run_seq: 3 })}\n\n`,
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => createSseResponse(sseChunks)),
    );

    const events: RunEvent[] = [];
    const errors: string[] = [];
    const transportErrors: TransportErrorEvent[] = [];
    const client = createLiveClient();

    client.streamEvents(
      (ev) => events.push(ev),
      (msg) => errors.push(msg),
      (err) => transportErrors.push(err),
    );

    await vi.waitFor(() => {
      expect(events).toHaveLength(3);
    });

    expect(events[0].replayed).toBe(true);
    expect(events[1].replayed).toBe(true);
    expect(events[2].replayed).toBeUndefined();
    expect(events[0].seq).toBe(2);
    expect(events[1].seq).toBe(2);
    expect(events[2].seq).toBe(3);
    expect(events[0].message).toBe(events[2].message);
    expect(events[0].timestamp).toBe(events[2].timestamp);
    expect(errors).toEqual(["transport_error"]);
    expect(transportErrors).toEqual([
      { error: "transport_error", detail: "malformed_error_payload" },
    ]);
  });

  it("streamEvents parses and forwards Normalization lifecycle events with normalized_length, provenance, and error_code", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-norm-sse",
      version: "0.1.0",
    };
    const inputHash = "a".repeat(64);
    const baseMeta = {
      kind: "status",
      run_id: "run-norm-sse",
      stage: "ingestion",
      operation: "normalization",
      reader: "ChatInputReader",
      reader_id: "chat_input_reader",
      source_type: "chat_input",
      input_id: "inp-norm-sse",
      input_hash: inputHash,
    };
    const sseChunks = [
      `id: 11\nevent: message\ndata: ${JSON.stringify({ ...baseMeta, seq: 11, run_seq: 7, phase: "started", message: "Normalizing cleaned text", timestamp: "2026-12-30T10:00:01Z" })}\n\n`,
      `id: 12\nevent: message\ndata: ${JSON.stringify({ ...baseMeta, seq: 12, run_seq: 8, phase: "completed", normalized_length: 84, message: "Normalization completed: intra-line spaces refined (84 characters)", timestamp: "2026-12-30T10:00:02Z" })}\n\n`,
      `id: 13\nevent: message\ndata: ${JSON.stringify({ ...baseMeta, seq: 13, run_seq: 9, phase: "failed", error_code: "normalization_content_loss", message: "Normalization failed", timestamp: "2026-12-30T10:00:03Z" })}\n\n`,
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => createSseResponse(sseChunks)),
    );

    const events: RunEvent[] = [];
    const errors: string[] = [];
    const transportErrors: TransportErrorEvent[] = [];
    const client = createLiveClient();

    client.streamEvents(
      (ev) => events.push(ev),
      (msg) => errors.push(msg),
      (err) => transportErrors.push(err),
    );

    await vi.waitFor(() => {
      expect(events).toHaveLength(3);
    });

    expect(errors).toEqual([]);
    expect(transportErrors).toEqual([]);
    expect(events[0]).toMatchObject({
      seq: 11,
      run_seq: 7,
      operation: "normalization",
      phase: "started",
      reader: "ChatInputReader",
      reader_id: "chat_input_reader",
      source_type: "chat_input",
      input_id: "inp-norm-sse",
      input_hash: inputHash,
    });
    expect(events[1]).toMatchObject({
      seq: 12,
      run_seq: 8,
      operation: "normalization",
      phase: "completed",
      normalized_length: 84,
      reader: "ChatInputReader",
      reader_id: "chat_input_reader",
      source_type: "chat_input",
      input_id: "inp-norm-sse",
      input_hash: inputHash,
    });
    expect(events[2]).toMatchObject({
      seq: 13,
      run_seq: 9,
      operation: "normalization",
      phase: "failed",
      error_code: "normalization_content_loss",
      reader: "ChatInputReader",
      reader_id: "chat_input_reader",
      source_type: "chat_input",
      input_id: "inp-norm-sse",
      input_hash: inputHash,
    });
  });

  it("streamEvents parses and forwards Parsing lifecycle events with structure counts, provenance, and error_code", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-parse-sse",
      version: "0.1.0",
    };
    const inputHash = "b".repeat(64);
    const baseMeta = {
      kind: "status",
      run_id: "run-parse-sse",
      stage: "ingestion",
      operation: "parsing",
      reader: "ChatInputReader",
      reader_id: "chat_input_reader",
      source_type: "chat_input",
      input_id: "inp-parse-sse",
      input_hash: inputHash,
    };
    const sseChunks = [
      `id: 21\nevent: message\ndata: ${JSON.stringify({ ...baseMeta, seq: 21, run_seq: 9, phase: "started", message: "Parsing structural note components", timestamp: "2026-12-30T11:00:01Z" })}\n\n`,
      `id: 22\nevent: message\ndata: ${JSON.stringify({ ...baseMeta, seq: 22, run_seq: 10, phase: "completed", note_type: "Observation", headings_count: 2, relations_count: 3, tags_count: 1, has_frontmatter: true, structural_issues_count: 0, message: "Parsing completed", timestamp: "2026-12-30T11:00:02Z" })}\n\n`,
      `id: 23\nevent: message\ndata: ${JSON.stringify({ ...baseMeta, seq: 23, run_seq: 11, phase: "failed", error_code: "parsing_invalid_output", message: "Parsing failed", timestamp: "2026-12-30T11:00:03Z" })}\n\n`,
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => createSseResponse(sseChunks)),
    );

    const events: RunEvent[] = [];
    const errors: string[] = [];
    const transportErrors: TransportErrorEvent[] = [];
    const client = createLiveClient();

    client.streamEvents(
      (ev) => events.push(ev),
      (msg) => errors.push(msg),
      (err) => transportErrors.push(err),
    );

    await vi.waitFor(() => {
      expect(events).toHaveLength(3);
    });

    expect(errors).toEqual([]);
    expect(transportErrors).toEqual([]);
    expect(events[0]).toMatchObject({
      seq: 21,
      run_seq: 9,
      operation: "parsing",
      phase: "started",
      reader: "ChatInputReader",
      reader_id: "chat_input_reader",
      source_type: "chat_input",
      input_id: "inp-parse-sse",
      input_hash: inputHash,
    });
    expect(events[1]).toMatchObject({
      seq: 22,
      run_seq: 10,
      operation: "parsing",
      phase: "completed",
      note_type: "Observation",
      headings_count: 2,
      relations_count: 3,
      tags_count: 1,
      has_frontmatter: true,
      structural_issues_count: 0,
      reader_id: "chat_input_reader",
      source_type: "chat_input",
      input_id: "inp-parse-sse",
      input_hash: inputHash,
    });
    expect(events[2]).toMatchObject({
      seq: 23,
      run_seq: 11,
      operation: "parsing",
      phase: "failed",
      error_code: "parsing_invalid_output",
      reader_id: "chat_input_reader",
      source_type: "chat_input",
      input_id: "inp-parse-sse",
      input_hash: inputHash,
    });
  });
});

describe("SSE CRLF chunk-boundary parsing", () => {
  async function collectStreamFromChunks(chunks: string[]): Promise<{
    events: RunEvent[];
    errors: string[];
    transportErrors: TransportErrorEvent[];
  }> {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "secret-token",
      instanceId: "inst-crlf",
      version: "0.1.0",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => createSseResponse(chunks)),
    );
    const events: RunEvent[] = [];
    const errors: string[] = [];
    const transportErrors: TransportErrorEvent[] = [];
    const client = createLiveClient();
    client.streamEvents(
      (ev) => events.push(ev),
      (msg) => errors.push(msg),
      (err) => transportErrors.push(err),
    );
    await new Promise((r) => setTimeout(r, 25));
    return { events, errors, transportErrors };
  }

  it("handles CRLF delimiters entirely within one chunk and multiple frames in one chunk", async () => {
    const f1 = 'id: 1\r\nevent: message\r\ndata: {"seq":1,"run_seq":1,"kind":"run_started","run_id":"r-crlf","stage":"input","message":"a","timestamp":"2026-01-01T00:00:01Z"}\r\n\r\n';
    const f2 = 'id: 2\r\nevent: message\r\ndata: {"seq":2,"run_seq":2,"kind":"status","run_id":"r-crlf","stage":"retrieval","operation":"query_preparation","phase":"completed","message":"b","timestamp":"2026-01-01T00:00:02Z"}\r\n\r\n';
    const res = await collectStreamFromChunks([f1 + f2]);
    expect(res.errors).toEqual([]);
    expect(res.events.map((e) => e.seq)).toEqual([1, 2]);
    expect(res.events.map((e) => e.message)).toEqual(["a", "b"]);
  });

  it("handles \\r at end of chunk 1 and \\n at start of chunk 2, plus delimiter split across multiple chunk boundaries", async () => {
    const res = await collectStreamFromChunks([
      'id: 1\r',
      '\nevent: message\r',
      '\ndata: {"seq":1,"run_seq":1,"kind":"run_started","run_id":"r-split","stage":"input","message":"ok","timestamp":"t1"}\r',
      '\n\r',
      '\n',
    ]);
    expect(res.errors).toEqual([]);
    expect(res.events).toHaveLength(1);
    expect(res.events[0].seq).toBe(1);
    expect(res.events[0].message).toBe("ok");
  });

  it("produces identical parsed frames whether CRLF stream arrives in 1 chunk or 1-char chunks", async () => {
    const fullStream =
      ': keepalive\r\n\r\n' +
      'id: 1\r\nevent: replay\r\ndata: {"seq":1,"run_seq":1,"kind":"run_started","run_id":"r-eq",\r\ndata: "stage":"input","message":"one","timestamp":"t1"}\r\n\r\n' +
      'id: 2\r\nevent: message\r\ndata: {"seq":2,"run_seq":2,"kind":"status","run_id":"r-eq","stage":"retrieval","operation":"candidate_retrieval","phase":"started","message":"two","timestamp":"t2"}\r\n\r\n';

    const single = await collectStreamFromChunks([fullStream]);
    vi.unstubAllGlobals();
    const charByChar = await collectStreamFromChunks(fullStream.split(""));

    expect(charByChar).toEqual(single);
    expect(charByChar.events).toHaveLength(2);
    expect(charByChar.events[0].replayed).toBe(true);
    expect(charByChar.events[1].replayed).toBeUndefined();
    expect(charByChar.events[0].stage).toBe("input");
    expect(charByChar.events[0].message).toBe("one");
  });

  it("handles multi-line data with CRLF and replay frame split across arbitrary chunks", async () => {
    const res = await collectStreamFromChunks([
      'id: 10\r\nevent: repl',
      'ay\r\ndata: {"seq":10,"run_seq":3,"kind":"status",\r',
      '\ndata: "run_id":"r-ml","stage":"retrieval",\r\n',
      'data: "operation":"relevance_assessment","query_unit_id":"qu-7","phase":"completed","message":"ml","timestamp":"t10"}\r',
      '\n\r\n',
    ]);
    expect(res.errors).toEqual([]);
    expect(res.events).toHaveLength(1);
    expect(res.events[0]).toMatchObject({
      seq: 10,
      run_seq: 3,
      query_unit_id: "qu-7",
      operation: "relevance_assessment",
      replayed: true,
    });
  });

  it("handles transport_eviction error frame with CRLF split across chunks without forwarding to onEvent", async () => {
    const res = await collectStreamFromChunks([
      'event: error\r',
      '\ndata: {"error":"transport_eviction","cursor":2,\r',
      '\ndata: "min_seq":9,"total_evicted":7}\r',
      '\n\r',
      '\n',
    ]);
    expect(res.events).toEqual([]);
    expect(res.errors).toEqual(["transport_eviction"]);
    expect(res.transportErrors).toEqual([
      { error: "transport_eviction", cursor: 2, min_seq: 9, total_evicted: 7 },
    ]);
  });

  it("dispatches EOF after complete CRLF frame cleanly and does NOT dispatch incomplete trailing frame at EOF", async () => {
    const completePlusIncomplete = [
      'id: 1\r\nevent: message\r\ndata: {"seq":1,"run_seq":1,"kind":"run_started","run_id":"r-eof","stage":"input","message":"complete","timestamp":"t1"}\r\n\r\n',
      'id: 2\r\nevent: message\r\ndata: {"seq":2,"run_seq":2,"kind":"status","run_id":"r-eof","stage":"input","message":"incomplete"',
    ];
    const res = await collectStreamFromChunks(completePlusIncomplete);
    expect(res.errors).toEqual([]);
    expect(res.events).toHaveLength(1);
    expect(res.events[0].message).toBe("complete");

    const splitter = createSseFrameSplitter();
    expect(splitter.push(completePlusIncomplete[0])).toHaveLength(1);
    expect(splitter.hasPendingData()).toBe(false);
    expect(splitter.push(completePlusIncomplete[1])).toEqual([]);
    expect(splitter.hasPendingData()).toBe(true);
  });

  it("parseSseFrame preserves metadata_extraction privacy-safe summary fields", () => {
    const payload = {
      seq: 20,
      run_seq: 6,
      kind: "status",
      run_id: "r-meta",
      stage: "ingestion",
      operation: "metadata_extraction",
      phase: "completed",
      origin_kind: "External",
      has_title: true,
      has_origin: true,
      has_origin_source: true,
      has_registration_date: true,
      invalid_declared_date: true,
      relations_count: 2,
      tags_count: 1,
      related_concepts_count: 3,
      has_alternative_title: false,
      chunk_count: null,
      pending_fields: ["alternative_title", "chunk_count"],
      message: "ok",
      timestamp: "2026-12-31T00:00:00Z",
    };
    const parsed = parseSseFrame(`id: 20\nevent: message\ndata: ${JSON.stringify(payload)}`);
    expect(parsed.type).toBe("event");
    if (parsed.type === "event") {
      expect(parsed.event).toMatchObject({
        operation: "metadata_extraction",
        phase: "completed",
        origin_kind: "External",
        has_title: true,
        invalid_declared_date: true,
        relations_count: 2,
        tags_count: 1,
        related_concepts_count: 3,
        chunk_count: null,
        pending_fields: ["alternative_title", "chunk_count"],
      });
    }
  });

  it("parseSseFrame preserves chunking privacy-safe summary fields", () => {
    const payload = {
      seq: 21,
      run_seq: 7,
      kind: "status",
      run_id: "r-chunk",
      stage: "ingestion",
      operation: "chunking",
      phase: "completed",
      chunk_count: 2,
      chunk_sizes: [120, 85],
      min_chunk_chars: 85,
      max_chunk_chars: 120,
      total_chunk_chars: 205,
      oversized_chunk_count: 0,
      overlap_chars: 0,
      message: "ok",
      timestamp: "2026-12-31T00:00:00Z",
    };
    const parsed = parseSseFrame(`id: 21\nevent: message\ndata: ${JSON.stringify(payload)}`);
    expect(parsed.type).toBe("event");
    if (parsed.type === "event") {
      expect(parsed.event).toMatchObject({
        operation: "chunking",
        phase: "completed",
        chunk_count: 2,
        chunk_sizes: [120, 85],
        total_chunk_chars: 205,
        oversized_chunk_count: 0,
        overlap_chars: 0,
      });
    }
  });
});
