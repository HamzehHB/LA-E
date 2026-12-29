/// <reference path="./node.d.ts" />
import { test, expect } from "@playwright/test";
import * as child_process from "child_process";
import * as fs from "fs";
import * as path from "path";
import * as url from "url";
import { isProcessExited, terminateProcess, removeDirSafely } from "./process_lifecycle";

interface ServerInfo {
  url: string;
  port: number;
  token: string;
  instance_id: string;
  staging_dir: string;
  audit_dir: string;
  vault_dir?: string;
}

let serverProcess: child_process.ChildProcess | null = null;
let serverInfo: ServerInfo | null = null;
let tempTestDir: string = "";

const __dirname = url.fileURLToPath(new URL(".", import.meta.url));
const WORKSPACE_ROOT = path.resolve(__dirname, "../..");
const PYTHON_PATH = process.env.PYTHON_PATH || path.resolve(WORKSPACE_ROOT, "Venv/Scripts/python.exe");
const AUTHORIZED_TEST_OUTPUT_DIR = path.resolve(WORKSPACE_ROOT, "tests/output/playwright_e2e");

async function startTestServer(): Promise<ServerInfo> {
  tempTestDir = path.resolve(
    AUTHORIZED_TEST_OUTPUT_DIR,
    `.e2e_run_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`
  );
  fs.mkdirSync(tempTestDir, { recursive: true });

  const harnessScript = path.resolve(WORKSPACE_ROOT, "tests/e2e/e2e_server_harness.py");
  const webRoot = path.resolve(WORKSPACE_ROOT, "frontend/dist");

  return new Promise((resolve, reject) => {
    const proc = child_process.spawn(
      PYTHON_PATH,
      [harnessScript, "--web-root", webRoot, "--data-dir", tempTestDir],
      {
        cwd: WORKSPACE_ROOT,
        stdio: ["pipe", "pipe", "pipe"],
      }
    );

    serverProcess = proc;
    let stdoutData = "";
    let stderrData = "";
    let started = false;
    let cleanedUp = false;

    let cleanupStartupListeners = () => {};

    const handleStartupFailure = async (reason: string, originalErr?: Error) => {
      if (cleanedUp) return;
      cleanedUp = true;
      clearTimeout(timeout);
      cleanupStartupListeners();
      serverProcess = null;

      const cleanupErrors: string[] = [];
      let processConfirmedTerminated = false;

      try {
        await terminateProcess(proc);
        processConfirmedTerminated = isProcessExited(proc);
      } catch (tErr) {
        const msg = tErr instanceof Error ? tErr.message : String(tErr);
        cleanupErrors.push(`Process termination failed: ${msg}`);
      }

      // Strictly verify process termination before directory removal
      if (processConfirmedTerminated) {
        try {
          await removeDirSafely(tempTestDir);
        } catch (rmErr) {
          const msg = rmErr instanceof Error ? rmErr.message : String(rmErr);
          cleanupErrors.push(`Directory cleanup failed: ${msg}`);
        }
      } else {
        cleanupErrors.push(
          `Directory cleanup skipped: temporary directory '${tempTestDir}' was retained to avoid mutating files while process exit remains unconfirmed.`
        );
      }

      if (cleanupErrors.length > 0) {
        const aggregatedMsg = `E2E server startup failed: ${reason}. Additionally, cleanup issues occurred: [${cleanupErrors.join(
          "; "
        )}]. Stderr: ${stderrData}`;
        reject(new Error(aggregatedMsg));
      } else {
        const failureMessage = `E2E server startup failed: ${reason}. Stderr: ${stderrData}`;
        reject(originalErr || new Error(failureMessage));
      }
    };

    const timeout = setTimeout(() => {
      if (!started) {
        void handleStartupFailure("Timeout (20s) waiting for E2E server ready signal");
      }
    }, 20000);

    proc.stdout?.on("data", (chunk: { toString(enc?: string): string }) => {
      stdoutData += chunk.toString("utf-8");
      const lines = stdoutData.split("\n");
      for (const line of lines) {
        if (line.startsWith("READY:")) {
          started = true;
          clearTimeout(timeout);
          cleanupStartupListeners();
          try {
            const parsed = JSON.parse(line.slice(6)) as ServerInfo;
            resolve(parsed);
          } catch (e) {
            void handleStartupFailure(
              `Failed to parse READY JSON: ${line}`,
              e instanceof Error ? e : new Error(String(e))
            );
          }
          return;
        }
      }
    });

    proc.stderr?.on("data", (chunk: { toString(enc?: string): string }) => {
      stderrData += chunk.toString("utf-8");
    });

    const onExit = (code: number | null) => {
      if (!started) {
        void handleStartupFailure(`Process exited prematurely with code ${code}`);
      }
    };

    const onError = (err: Error) => {
      if (!started) {
        void handleStartupFailure(`Process spawn error: ${err.message}`, err);
      }
    };

    cleanupStartupListeners = () => {
      proc.removeListener("exit", onExit);
      proc.removeListener("error", onError);
    };

    proc.on("exit", onExit);
    proc.on("error", onError);
  });
}

async function stopTestServer(): Promise<void> {
  const proc = serverProcess;
  serverProcess = null;
  const dir = tempTestDir;
  tempTestDir = "";

  if (proc) {
    await terminateProcess(proc);
  }

  if (dir) {
    if (!proc || isProcessExited(proc)) {
      await removeDirSafely(dir);
    } else {
      throw new Error(
        `Directory cleanup skipped in stopTestServer: temporary directory '${dir}' was retained because process termination could not be confirmed.`
      );
    }
  }
}

test.describe("Human Review End-to-End Browser Suite", () => {
  test.beforeAll(async () => {
    serverInfo = await startTestServer();
  });

  test.afterAll(async () => {
    await stopTestServer();
  });

  test.beforeEach(async ({ page }) => {
    // Pre-seed localStorage to bypass introductory welcome modal and tutorials
    await page.addInitScript(() => {
      localStorage.setItem("lae-welcomed", "1");
      localStorage.setItem("lae-first-vault", "1");
      localStorage.setItem("lae-first-staging", "1");
      localStorage.setItem("lae-first-audit", "1");
    });
  });

  test("CREATE Path: Submit observation -> green banner -> approve -> execution & passed audit record", async ({ page }) => {
    expect(serverInfo).not.toBeNull();
    const info = serverInfo!;

    // Navigate to local UI served by Python LauncherServer
    await page.goto(info.url);

    // Ensure title and main components are loaded
    await expect(page).toHaveTitle(/LivingAuthenticity/);

    // Verify chat composer is available and displays read-only chat_input source indicator
    const composerTextarea = page.locator("#chat-composer-textarea");
    await expect(composerTextarea).toBeVisible();
    const sourceIndicator = page.locator('[data-input-source="chat_input"]');
    await expect(sourceIndicator).toBeVisible();
    const typeIndicator = page.locator('.composer-type-indicator[data-input-type="text"]');
    await expect(typeIndicator).toBeVisible();
    await expect(page.locator('.composer-form input[type="file"]')).toHaveCount(0);

    // Enter empirical observation designed to trigger CREATE proposal in dynamic E2E synthesis
    const observationText =
      "Observation: People often share calm morning rituals and daily sequence repeats across community notes.";
    await composerTextarea.fill(observationText);
    await expect(sourceIndicator).toBeVisible();

    // Submit the run
    const submitBtn = page.locator("button.submit-btn");
    await expect(submitBtn).toBeEnabled();
    await submitBtn.click();

    // Verify UI enters processing and proposal review card appears
    const proposalCard = page.locator(".proposal-content");
    await expect(proposalCard).toBeVisible({ timeout: 15000 });

    // Verify Executable Action banner (Green)
    const execBanner = page.locator(".proposal-executability-banner.exec-create");
    await expect(execBanner).toBeVisible();
    await expect(execBanner).toContainText("Executable Action (CREATE)");

    // Verify proposal metadata is rendered
    const titleEl = page.locator(".proposal-title");
    await expect(titleEl).toContainText("People often share calm morning rituals");

    const reasonEl = page.locator(".proposal-reason");
    await expect(reasonEl).toBeVisible();

    const detailsBox = page.locator(".proposal-details-box");
    await expect(detailsBox).toBeVisible();

    // Extract exact run_id from the proposal identity labels in the review UI
    const runIdCode = page.locator(".run-id-label code");
    await expect(runIdCode).toBeVisible();
    const runId = (await runIdCode.textContent())?.trim() ?? "";
    expect(runId).toBeTruthy();

    // Verify Approve button is present and click it
    const approveBtn = page.locator("button.btn.approve:has-text('Approve')");
    await expect(approveBtn).toBeVisible();
    await expect(approveBtn).toBeEnabled();

    await approveBtn.click();

    // Verify workflow transitions to completion
    const timeline = page.locator("ol.timeline");
    await expect(timeline).toBeVisible();

    const reviewStage = page.locator("ol.timeline li:has-text('Human Review')");
    await expect(reviewStage).toHaveAttribute("data-state", "completed", { timeout: 15000 });

    const execStage = page.locator("ol.timeline li:has-text('Controlled Execution')");
    await expect(execStage).toHaveAttribute("data-state", "completed", { timeout: 15000 });

    const auditStage = page.locator("ol.timeline li:has-text('Audit')");
    await expect(auditStage).toHaveAttribute("data-state", "completed", { timeout: 15000 });

    const sourceSelectionPill = page.locator('[data-substep="source_selection"]');
    await expect(sourceSelectionPill).toHaveAttribute("data-status", "completed", { timeout: 15000 });

    const encodingBoundaryPill = page.locator('[data-substep="encoding_boundary"]');
    await expect(encodingBoundaryPill).toHaveAttribute("data-status", "completed", { timeout: 15000 });

    // Filesystem Invariant: Staged markdown note written to isolated staging directory
    const stagedFiles = fs.readdirSync(info.staging_dir).filter((f: string) => f.endsWith(".md"));
    expect(stagedFiles.length).toBeGreaterThanOrEqual(1);

    const stagedContent = fs.readFileSync(path.join(info.staging_dir, stagedFiles[0]), "utf-8");
    expect(stagedContent).toContain("Observation: People often share calm morning rituals and daily sequence repeats across community notes.");
    expect(stagedContent).toContain("## LLM synthesis");
    expect(stagedContent).toContain("People often share calm morning rituals and the pattern repeats daily.");

    // Filesystem Invariant: Durable audit record persisted in audit/passed/audit.jsonl
    const passedAuditPath = path.join(info.audit_dir, "passed", "audit.jsonl");
    expect(fs.existsSync(passedAuditPath)).toBe(true);

    const auditLines: Record<string, unknown>[] = fs
      .readFileSync(passedAuditPath, "utf-8")
      .trim()
      .split("\n")
      .filter(Boolean)
      .map((l: string) => JSON.parse(l));

    // Filter audit records by exact run_id and assert bijective receipt uniqueness (exactly one matching record)
    const matchingRecords = auditLines.filter((r) => r.run_id === runId);
    expect(matchingRecords).toHaveLength(1);

    const createRecord = matchingRecords[0];
    expect(createRecord.run_id).toBe(runId);
    expect(createRecord.proposal_action).toBe("CREATE");
    expect(createRecord.terminal_outcome).toBe("executed");
    expect(createRecord.approval_approved).toBe(true);
    expect(createRecord.execution_executed).toBe(true);
    expect(createRecord.audit_phase).toBe("post_execution");
    expect(createRecord.storage_category).toBe("passed");
    expect(String(createRecord.query_source ?? "")).toMatch(/^chat_input:inp-[0-9a-f]{12}$/);
    expect(String(createRecord.input_hash ?? "")).toMatch(/^[0-9a-f]{64}$/);

    // Two-Phase Audit Contract: Pre-execution safety checkpoint in audit/failed/audit.jsonl
    const failedAuditPath = path.join(info.audit_dir, "failed", "audit.jsonl");
    expect(fs.existsSync(failedAuditPath)).toBe(true);

    const failedLines: Record<string, unknown>[] = fs
      .readFileSync(failedAuditPath, "utf-8")
      .trim()
      .split("\n")
      .filter(Boolean)
      .map((l: string) => JSON.parse(l));

    const matchingFailedRecords = failedLines.filter((r) => r.run_id === runId);
    // Exactly one matching pre-execution checkpoint exists for this run_id
    expect(matchingFailedRecords).toHaveLength(1);

    const preCheckpoint = matchingFailedRecords[0];
    expect(preCheckpoint.run_id).toBe(runId);
    expect(preCheckpoint.audit_phase).toBe("pre_execution");
    expect(preCheckpoint.terminal_outcome).toBe("approved_pending_execution");
    expect(preCheckpoint.proposal_action).toBe("CREATE");
    expect(preCheckpoint.approval_approved).toBe(true);
    expect(preCheckpoint.revalidation_performed).toBe(true);
    expect(preCheckpoint.revalidation_valid).toBe(true);
    expect(preCheckpoint.execution_attempted).toBe(false);
    expect(preCheckpoint.execution_executed).toBe(false);
    expect(preCheckpoint.storage_category).toBe("failed");
    expect(preCheckpoint.record_id).not.toBe(createRecord.record_id);
    expect(preCheckpoint.proposal_hash).toBe(createRecord.proposal_hash);

    // Strict Partition Invariant: zero unexpected records (multiple checkpoints, post-execution, or execution failures)
    const unexpectedFailedRecords = matchingFailedRecords.filter(
      (r) => r.audit_phase !== "pre_execution" || r.execution_attempted === true
    );
    expect(unexpectedFailedRecords).toHaveLength(0);
  });

  test("Non-CREATE Path: Submit text -> warning banner -> acknowledge -> zero staging & failed/held audit", async ({ page }) => {
    expect(serverInfo).not.toBeNull();
    const info = serverInfo!;

    await page.goto(info.url);

    // Enter non-CREATE observation text
    const composerTextarea = page.locator("#chat-composer-textarea");
    await expect(composerTextarea).toBeVisible();

    const nonCreateText =
      "Empirical investigation of reflective agency and ontological congruence in cognitive agents.";
    await composerTextarea.fill(nonCreateText);

    // Submit
    const submitBtn = page.locator("button.submit-btn");
    await expect(submitBtn).toBeEnabled();
    await submitBtn.click();

    // Verify UI renders non-executable warning banner
    const warningBanner = page.locator(".proposal-executability-banner.non-exec-review");
    await expect(warningBanner).toBeVisible({ timeout: 15000 });
    await expect(warningBanner).toContainText("Non-Executable Proposal (NEEDS_REVIEW)");
    await expect(warningBanner).toContainText("no execution will occur");

    // Strictly ensure NO "Approve" button is present
    const approveBtn = page.locator("button.btn.approve:has-text('Approve')");
    await expect(approveBtn).toHaveCount(0);

    // Dedicated Acknowledge button is present
    const acknowledgeBtn = page.locator("button.btn.acknowledge:has-text('Acknowledge')");
    await expect(acknowledgeBtn).toBeVisible();
    await expect(acknowledgeBtn).toBeEnabled();

    // Extract exact run_id from the proposal identity labels in the review UI
    const runIdCode = page.locator(".run-id-label code");
    await expect(runIdCode).toBeVisible();
    const runId = (await runIdCode.textContent())?.trim() ?? "";
    expect(runId).toBeTruthy();

    // Record staging directory state before acknowledgment
    const stagingBefore = fs.readdirSync(info.staging_dir).filter((f: string) => f.endsWith(".md"));

    // Click Acknowledge
    await acknowledgeBtn.click();

    // Verify UI acknowledgment confirmation
    const ackConfirmation = page.locator(".ok-text:has-text('Acknowledged')");
    await expect(ackConfirmation).toBeVisible({ timeout: 15000 });

    // Downstream execution stage must NOT be completed
    const execStage = page.locator("ol.timeline li:has-text('Controlled Execution')");
    const execState = await execStage.getAttribute("data-state");
    expect(execState).not.toBe("completed");

    // Filesystem Invariant: Strictly zero files created in staging directory
    const stagingAfter = fs.readdirSync(info.staging_dir).filter((f: string) => f.endsWith(".md"));
    expect(stagingAfter.length).toBe(stagingBefore.length);

    // Filesystem Invariant: Durable audit record in audit/failed/audit.jsonl
    const failedAuditPath = path.join(info.audit_dir, "failed", "audit.jsonl");
    expect(fs.existsSync(failedAuditPath)).toBe(true);

    const auditLines: Record<string, unknown>[] = fs
      .readFileSync(failedAuditPath, "utf-8")
      .trim()
      .split("\n")
      .filter(Boolean)
      .map((l: string) => JSON.parse(l));

    // Filter audit records by exact run_id and assert bijective receipt uniqueness (exactly one matching record)
    const matchingRecords = auditLines.filter((r) => r.run_id === runId);
    expect(matchingRecords).toHaveLength(1);

    const ackRecord = matchingRecords[0];
    expect(ackRecord.run_id).toBe(runId);
    expect(ackRecord.proposal_action).toBe("NEEDS_REVIEW");
    expect(ackRecord.human_review_state).toBe("acknowledged_non_executable");
    expect(ackRecord.approval_approved).toBe(false);
    expect(ackRecord.execution_executed).toBe(false);
    expect(ackRecord.terminal_outcome).toBe("held_non_executable");

    // Strict Partition Invariant: zero records with this run_id exist in audit/passed/audit.jsonl
    const passedAuditPath = path.join(info.audit_dir, "passed", "audit.jsonl");
    if (fs.existsSync(passedAuditPath)) {
      const passedLines: Record<string, unknown>[] = fs
        .readFileSync(passedAuditPath, "utf-8")
        .trim()
        .split("\n")
        .filter(Boolean)
        .map((l: string) => JSON.parse(l));
      const crossPartitionRecords = passedLines.filter((r) => r.run_id === runId);
      expect(crossPartitionRecords).toHaveLength(0);
    }
  });

  test("Security & Cancellation: Reject action mismatch & stopped status on cancellation before decision", async ({ page, request }) => {
    expect(serverInfo).not.toBeNull();
    const info = serverInfo!;

    // 1. Backend wire security: Contradictory action rejection (HTTP 400)
    const mismatchResp = await request.post(`${info.url}api/approve`, {
      headers: {
        "X-LAE-Token": info.token,
        "Content-Type": "application/json",
      },
      data: {
        run_id: "test-run-mismatch",
        proposal_hash: "hash-001",
        action: "CREATE",
        proposal_action: "NEEDS_REVIEW",
      },
    });
    expect(mismatchResp.status()).toBe(400);

    // 2. Missing run_id rejection (HTTP 400)
    const missingRunIdResp = await request.post(`${info.url}api/run/accept`, {
      headers: {
        "X-LAE-Token": info.token,
        "Content-Type": "application/json",
      },
      data: {
        proposal_hash: "hash-002",
      },
    });
    expect(missingRunIdResp.status()).toBe(400);

    // 3. UI Cancellation before decision marks review as stopped, never completed
    await page.goto(info.url);
    const composerTextarea = page.locator("#chat-composer-textarea");
    await composerTextarea.fill(
      "Observation: Testing run cancellation before decision. Calm morning rituals and daily sequence repeats."
    );

    const submitBtn = page.locator("button.submit-btn");
    await submitBtn.click();

    // Wait until proposal appears
    const reviewCard = page.locator(".proposal-executability-banner");
    await expect(reviewCard).toBeVisible({ timeout: 15000 });

    // Cancel the run via the UI cancel button in the current audit panel
    const cancelBtn = page.locator(".current-audit-overlay button.cancel-run-btn");
    await expect(cancelBtn).toBeVisible({ timeout: 15000 });
    await cancelBtn.click();

    // Human review stage must be marked stopped, NOT completed
    const reviewStage = page.locator("ol.timeline li:has-text('Human Review')");
    await expect(reviewStage).toHaveAttribute("data-state", "stopped", { timeout: 15000 });

    // Execution stage must remain pending / stopped, NOT completed
    const execStage = page.locator("ol.timeline li:has-text('Controlled Execution')");
    const execState = await execStage.getAttribute("data-state");
    expect(execState).not.toBe("completed");

    // Audit stage must be marked 'logged' reflecting the emergency operational record persisted on cancellation
    const auditStage = page.locator("ol.timeline li:has-text('Audit')");
    await expect(auditStage).toHaveAttribute("data-state", "logged", { timeout: 15000 });
  });

  test("VAULT MODE: User Vault Selection Through Application -> Ingest synthetic vault -> CREATE path -> execution & zero vault mutation", async ({ page }) => {
    expect(serverInfo).not.toBeNull();
    const info = serverInfo!;
    expect(info.vault_dir).toBeTruthy();

    // Snapshot vault files before run
    const readVaultState = (dir: string) => {
      const state: Record<string, string> = {};
      const walk = (d: string) => {
        for (const item of fs.readdirSync(d)) {
          const full = path.join(d, item);
          if (fs.statSync(full).isDirectory()) {
            walk(full);
          } else {
            state[full] = fs.readFileSync(full, "utf-8");
          }
        }
      };
      walk(dir);
      return state;
    };

    const initialVaultState = readVaultState(info.vault_dir!);
    expect(Object.keys(initialVaultState).length).toBeGreaterThanOrEqual(12);

    // Suppress onboarding modals in browser state
    await page.addInitScript(() => {
      localStorage.setItem("lae-first-vault", "1");
      localStorage.setItem("lae-welcome-dismissed", "1");
    });

    await page.goto(info.url);
    await expect(page).toHaveTitle(/LivingAuthenticity/);
    await expect(page.locator("#chat-composer-textarea")).toBeVisible();

    // Priority A Step 1: Prove browser opens application in unconfigured TEST MODE
    await expect(page.locator(".live-status-pill .live-dot.on")).toBeVisible({ timeout: 15000 });
    const testTab = page.locator("button.tab-test");
    await expect(testTab).toBeVisible({ timeout: 15000 });

    // Priority A Step 2: Set up response listener for POST /api/folders/pick
    const pickPromise = page.waitForResponse(
      (resp) => resp.url().includes("/api/folders/pick") && resp.request().method() === "POST",
      { timeout: 15000 }
    );

    // Priority A Step 3: Invoke user-facing Vault folder-selection control
    await testTab.click();

    // Priority A Step 4: Verify actual folder-selection endpoint returned the authorized synthetic Vault
    const pickResponse = await pickPromise;
    expect(pickResponse.status()).toBe(200);
    const pickJson = (await pickResponse.json()) as { status: string; display: string };
    expect(pickJson.status).toBe("configured");
    expect(pickJson.display).toBe("synthetic_vault");

    // Priority A Step 5: Application visibly confirms selected Vault (button is tab-vault.ok and badge shows synthetic_vault)
    const vaultBtn = page.locator("button.tab-vault.ok");
    await expect(vaultBtn).toBeVisible({ timeout: 15000 });
    const badge = page.locator("button.tab-vault span.badge.ok");
    await expect(badge).toBeVisible();
    await expect(badge).toHaveText("synthetic_vault");

    // Priority A Step 6: Enter novel observation distinct from all vault notes
    const composerTextarea = page.locator("#chat-composer-textarea");
    await composerTextarea.fill(
      "Observation: Urban bicyclists frequently navigate dedicated green corridors faster during evening commutes."
    );

    const submitBtn = page.locator("button.submit-btn");
    await submitBtn.click();

    // Priority A Step 7: Verify Executable Action banner (Green) and proposal review
    const execBanner = page.locator(".proposal-executability-banner.exec-create");
    await expect(execBanner).toBeVisible({ timeout: 15000 });
    await expect(execBanner).toContainText("Executable Action (CREATE)");
    await expect(page.locator(".proposal-title")).toContainText("Urban bicyclists", { timeout: 15000 });

    // Ensure run_id is resolved and populated before decision
    const runIdCode = page.locator(".run-id-label code");
    await expect(runIdCode).toBeVisible({ timeout: 15000 });
    const runId = (await runIdCode.textContent())?.trim() ?? "";
    expect(runId).toBeTruthy();

    // Approve the proposal
    const approveBtn = page.locator("button.btn.approve:has-text('Approve')");
    await expect(approveBtn).toBeVisible({ timeout: 15000 });
    await expect(approveBtn).toBeEnabled({ timeout: 15000 });
    await approveBtn.click();

    // Verify workflow transitions to completion
    const reviewStage = page.locator("ol.timeline li:has-text('Human Review')");
    await expect(reviewStage).toHaveAttribute("data-state", "completed", { timeout: 15000 });

    const execStage = page.locator("ol.timeline li:has-text('Controlled Execution')");
    await expect(execStage).toHaveAttribute("data-state", "completed", { timeout: 15000 });

    // Verify staged markdown note in staging directory
    const stagedFiles = fs.readdirSync(info.staging_dir).filter((f: string) => f.endsWith(".md"));
    expect(stagedFiles.length).toBeGreaterThanOrEqual(1);

    // Verify STRICT READ-ONLY PROTECTION on the synthetic Obsidian Vault:
    const postVaultState = readVaultState(info.vault_dir!);
    expect(postVaultState).toEqual(initialVaultState);
  });

  test("VAULT MODE: Duplicate detection against authentic Vault note -> DO_NOT_IMPORT & zero staging", async ({ page }) => {
    expect(serverInfo).not.toBeNull();
    const info = serverInfo!;

    // Suppress onboarding modals in browser state
    await page.addInitScript(() => {
      localStorage.setItem("lae-first-vault", "1");
      localStorage.setItem("lae-welcome-dismissed", "1");
    });

    const statePromise = page.waitForResponse(
      (resp) => resp.url().includes("/api/state") && resp.request().method() === "GET",
      { timeout: 15000 }
    );
    await page.goto(info.url);
    await statePromise;
    await expect(page).toHaveTitle(/LivingAuthenticity/);
    await expect(page.locator("#chat-composer-textarea")).toBeVisible();

    // Ensure application is connected and in Vault Mode
    await expect(page.locator(".live-status-pill .live-dot.on")).toBeVisible({ timeout: 15000 });
    const vaultBtn = page.locator("button.tab-vault");
    if (!(await vaultBtn.isVisible())) {
      await page.locator("button.tab-test").click();
    }
    await expect(vaultBtn).toBeVisible({ timeout: 15000 });

    // Clear staging before this test
    const initialStagedCount = fs.readdirSync(info.staging_dir).filter((f: string) => f.endsWith(".md")).length;

    // Submit identical duplicate text matching duplicate-target.md in vault
    const composerTextarea = page.locator("#chat-composer-textarea");
    await composerTextarea.fill(
      "Exact identical overlap statement: researchers often experience fatigue after four hours of continuous writing."
    );

    const submitBtn = page.locator("button.submit-btn");
    await submitBtn.click();

    // Proposal card should show non-executable warning banner
    const warningBanner = page.locator(".proposal-executability-banner");
    await expect(warningBanner).toBeVisible({ timeout: 15000 });
    await expect(warningBanner).toContainText(/Non-Executable (Action|Proposal)/);

    // Acknowledge button should be present for DO_NOT_IMPORT
    const ackBtn = page.locator("button.btn.acknowledge");
    await expect(ackBtn).toBeVisible({ timeout: 15000 });
    await expect(ackBtn).toBeEnabled({ timeout: 15000 });
    await ackBtn.click();

    // Verify UI acknowledgment confirmation
    const ackConfirmation = page.locator(".ok-text:has-text('Acknowledged')");
    await expect(ackConfirmation).toBeVisible({ timeout: 15000 });

    // Review stage must transition to completed once human acknowledges
    const reviewStage = page.locator("ol.timeline li:has-text('Human Review')");
    await expect(reviewStage).toHaveAttribute("data-state", "completed", { timeout: 15000 });

    // Controlled execution must NOT be completed
    const execStage = page.locator("ol.timeline li:has-text('Controlled Execution')");
    const execState = await execStage.getAttribute("data-state");
    expect(execState).not.toBe("completed");

    // Zero new staging files written
    const finalStagedCount = fs.readdirSync(info.staging_dir).filter((f: string) => f.endsWith(".md")).length;
    expect(finalStagedCount).toBe(initialStagedCount);
  });

  test("Input Validation E2E: Short input -> NEEDS_CLARIFICATION -> draft restored -> supplement -> resubmit -> ACCEPTED & Stage 2", async ({ page }) => {
    expect(serverInfo).not.toBeNull();
    const info = serverInfo!;

    await page.goto(info.url);
    await expect(page).toHaveTitle(/LivingAuthenticity/);

    const initialStagedCount = fs.readdirSync(info.staging_dir).filter((f: string) => f.endsWith(".md")).length;
    const failedAuditPath = path.join(info.audit_dir, "failed", "audit.jsonl");
    const initialFailedLines = fs.existsSync(failedAuditPath)
      ? fs.readFileSync(failedAuditPath, "utf-8").trim().split("\n").filter(Boolean).length
      : 0;

    // 1-2. Submit non-empty input below 50 letters using the real Composer
    const shortText = "Short E2E draft needing detail.";
    const composerTextarea = page.locator("#chat-composer-textarea");
    const submitBtn = page.locator("button.submit-btn");
    await composerTextarea.fill(shortText);
    await expect(submitBtn).toBeEnabled();
    await submitBtn.click();

    // 3-4. Verify real backend NEEDS_CLARIFICATION response & distinct clarification UI
    const recoveryCard = page.locator(".recovery-card");
    await expect(recoveryCard).toBeVisible({ timeout: 15000 });
    await expect(recoveryCard).toContainText("[NEEDS CLARIFICATION]");
    await expect(recoveryCard).toContainText(/Minimum 50 letters/i);
    await expect(recoveryCard.locator(".dismiss-btn")).toBeVisible();

    // 5. Verify original short draft is automatically restored and editable in Composer
    await expect(composerTextarea).toHaveValue(shortText, { timeout: 15000 });
    await expect(composerTextarea).toBeEnabled();

    // 6. Verify letter_count_check substep pill reflects actual failed outcome
    const letterCountPill = page.locator('[data-substep="letter_count_check"]');
    await expect(letterCountPill).toHaveAttribute("data-status", "failed", { timeout: 15000 });

    // 7. Verify Stage 2 was NOT entered (no ingestion completed, no new staged files, clarification audited privately)
    const afterClarStagedCount = fs.readdirSync(info.staging_dir).filter((f: string) => f.endsWith(".md")).length;
    expect(afterClarStagedCount).toBe(initialStagedCount);
    const ingestionStage = page.locator("ol.timeline li:has-text('INGESTION')");
    expect(await ingestionStage.getAttribute("data-state")).not.toBe("completed");
    expect(fs.existsSync(failedAuditPath)).toBe(true);
    const failedRawAfter = fs.readFileSync(failedAuditPath, "utf-8");
    expect(failedRawAfter).not.toContain(shortText);
    const newFailedLines = failedRawAfter.trim().split("\n").filter(Boolean).slice(initialFailedLines);
    const clarRec = newFailedLines
      .map((l: string) => JSON.parse(l) as Record<string, unknown>)
      .find((r) => r.terminal_outcome === "input_clarification_required");
    expect(clarRec).toBeDefined();
    expect(String(clarRec?.narrative ?? "")).toContain("Stage 1 Input Audit Narrative");

    // 8-9. Supplement restored draft in Composer to >= 50 letters and resubmit
    const supplementedText =
      `${shortText} Added authentic empirical observation details describing calm morning rituals for downstream Stage 2 processing.`;
    await composerTextarea.fill(supplementedText);
    await expect(submitBtn).toBeEnabled();
    await submitBtn.click();

    // 10-11. Verify accepted workflow proceeds through Stage 1 validation into Stage 2+ & review UI
    await expect(recoveryCard).toHaveCount(0, { timeout: 15000 });
    await expect(letterCountPill).toHaveAttribute("data-status", "completed", { timeout: 15000 });
    const noiseDefensePill = page.locator('[data-substep="noise_defense"]');
    await expect(noiseDefensePill).toHaveAttribute("data-status", "completed", { timeout: 15000 });
    await expect(ingestionStage).toHaveAttribute("data-state", "completed", { timeout: 15000 });
    await expect(page.locator(".proposal-title")).toBeVisible({ timeout: 15000 });

    // Cleanly cancel the open review run so later tests on the shared server start idle
    await page.evaluate(async () => {
      const boot = (window as unknown as { __LAE_BOOTSTRAP__?: { token: string } }).__LAE_BOOTSTRAP__;
      const hdr = { "X-LAE-Token": boot?.token || "", "Content-Type": "application/json" };
      for (let i = 0; i < 30; i++) {
        const st = await fetch("/api/state", { headers: hdr }).then((r) => r.json());
        if (!st?.active_run_id) break;
        if (i === 0) {
          await fetch("/api/cancel", { method: "POST", headers: hdr, body: JSON.stringify({ run_id: st.active_run_id }) });
        }
        await new Promise((r) => setTimeout(r, 100));
      }
    });
  });

  test("VAULT MODE: Authorize Sync from UI -> real POST /api/vault/sync/authorize with {} -> status fresh & Revoke", async ({ page }) => {
    expect(serverInfo).not.toBeNull();
    const info = serverInfo!;

    await page.addInitScript(() => {
      localStorage.setItem("lae-first-vault", "1");
      localStorage.setItem("lae-welcome-dismissed", "1");
    });

    const statePromise = page.waitForResponse(
      (resp) => resp.url().includes("/api/state") && resp.request().method() === "GET",
      { timeout: 15000 }
    );
    await page.goto(info.url);
    await statePromise;
    await expect(page.locator(".live-status-pill .live-dot.on")).toBeVisible({ timeout: 15000 });

    // Switch to Vault mode if currently in Test mode (after /api/state has hydrated)
    const vaultTabOk = page.locator("button.tab-vault.ok");
    if (!(await vaultTabOk.isVisible())) {
      const testTab = page.locator("button.tab-test");
      const pickPromise = page.waitForResponse(
        (resp) => resp.url().includes("/api/folders/pick") && resp.request().method() === "POST",
        { timeout: 15000 }
      );
      await testTab.click();
      const pickResp = await pickPromise;
      expect(pickResp.status()).toBe(200);
    }
    await expect(vaultTabOk).toBeVisible({ timeout: 15000 });

    // Open Database dropdown menu
    const dbMenuBtn = page.locator("button.menu-btn:has-text('Database')");
    await dbMenuBtn.click();

    const authorizeBtn = page.locator("button:has-text('Authorize Sync')");
    await expect(authorizeBtn).toBeVisible({ timeout: 10000 });
    await expect(authorizeBtn).toBeEnabled({ timeout: 10000 });

    let capturedReqBody = "";
    const authPromise = page.waitForResponse(
      (resp) => {
        if (resp.url().includes("/api/vault/sync/authorize") && resp.request().method() === "POST") {
          capturedReqBody = resp.request().postData() || "";
          return true;
        }
        return false;
      },
      { timeout: 20000 }
    );
    await authorizeBtn.click();
    const authResp = await authPromise;
    expect(authResp.status()).toBe(200);
    expect(capturedReqBody).toBe("{}");
    const parsedReq = JSON.parse(capturedReqBody || "{}") as Record<string, unknown>;
    expect(parsedReq).not.toHaveProperty("vault_root");

    const authJson = (await authResp.json()) as { indexed: boolean; vault_id: string; status: string };
    expect(authJson.indexed).toBe(true);
    expect(authJson.vault_id).toBeTruthy();

    // UI updates to authorized controls (Re-sync Now & Revoke Sync)
    await expect(page.locator("button:has-text('Re-sync Now')")).toBeVisible({ timeout: 15000 });
    const revokeBtn = page.locator("button:has-text('Revoke Sync')");
    await expect(revokeBtn).toBeVisible({ timeout: 15000 });
    await revokeBtn.click();
    await expect(page.locator("button:has-text('Authorize Sync')")).toBeVisible({ timeout: 15000 });
  });

  test("PAUSED RUN RECOVERY: empty Core pauses -> UI shows Retry/Fix/Stop -> Retry & Fix recover end-to-end", async ({ page }) => {
    expect(serverInfo).not.toBeNull();
    const info = serverInfo!;
    expect(info.vault_dir).toBeTruthy();

    const coreDir = path.join(info.vault_dir!, "01 Core");
    const backupDir = path.join(tempTestDir, "_e2e_core_backup");
    fs.mkdirSync(backupDir, { recursive: true });
    const movedFiles: string[] = [];

    const moveCoreOut = () => {
      if (!fs.existsSync(coreDir)) return;
      for (const f of fs.readdirSync(coreDir)) {
        if (f.endsWith(".md")) {
          const src = path.join(coreDir, f);
          const dst = path.join(backupDir, f);
          fs.writeFileSync(dst, fs.readFileSync(src, "utf-8"), "utf-8");
          fs.rmSync(src, { force: true });
          movedFiles.push(f);
        }
      }
    };
    const restoreCore = () => {
      while (movedFiles.length > 0) {
        const f = movedFiles.pop()!;
        const src = path.join(backupDir, f);
        if (fs.existsSync(src)) {
          const dst = path.join(coreDir, f);
          fs.writeFileSync(dst, fs.readFileSync(src, "utf-8"), "utf-8");
          fs.rmSync(src, { force: true });
        }
      }
    };

    try {
      const statePromise = page.waitForResponse(
        (resp) => resp.url().includes("/api/state") && resp.request().method() === "GET",
        { timeout: 15000 }
      );
      await page.goto(info.url);
      await statePromise;
      await expect(page.locator(".live-status-pill .live-dot.on")).toBeVisible({ timeout: 15000 });

      // Ensure no prior test left an active run awaiting human review on the shared server
      await page.evaluate(async () => {
        const boot = (window as unknown as { __LAE_BOOTSTRAP__?: { token: string } }).__LAE_BOOTSTRAP__;
        const hdr = { "X-LAE-Token": boot?.token || "", "Content-Type": "application/json" };
        for (let i = 0; i < 30; i++) {
          const st = await fetch("/api/state", { headers: hdr }).then((r) => r.json());
          if (!st?.active_run_id) break;
          if (i === 0) {
            await fetch("/api/cancel", { method: "POST", headers: hdr, body: JSON.stringify({ run_id: st.active_run_id }) });
          }
          await new Promise((r) => setTimeout(r, 150));
        }
      });

      // Ensure Vault mode is active
      const vaultTabOk = page.locator("button.tab-vault.ok");
      if (!(await vaultTabOk.isVisible())) {
        const pickPromise = page.waitForResponse(
          (resp) => resp.url().includes("/api/folders/pick") && resp.request().method() === "POST",
          { timeout: 15000 }
        );
        await page.locator("button.tab-test").click();
        expect((await pickPromise).status()).toBe(200);
      }
      await expect(vaultTabOk).toBeVisible({ timeout: 15000 });

      // 1) Pause on missing Core -> UI must show Core error guidance + Retry / Stop Run (NO #fix-input, NO Fix & Resume)
      moveCoreOut();
      const origText =
        "Observation: People often share calm morning rituals and daily sequence repeats across community notes.";
      await page.locator("#chat-composer-textarea").fill(origText);
      await page.locator("button.submit-btn").click();

      const retryBtn = page.locator(".safestop-card button").filter({ hasText: /Retry|تلاش مجدد/ });
      const fixBtn = page.locator(".safestop-card button").filter({ hasText: /Fix & Resume|اصلاح و ادامه/ });
      const stopBtn = page.locator(".safestop-card button").filter({ hasText: /Stop Run|توقف اجرا/ });
      await expect(retryBtn).toBeVisible({ timeout: 15000 });
      await expect(stopBtn).toBeVisible();
      await expect(fixBtn).toHaveCount(0);
      await expect(page.locator("#fix-input")).toHaveCount(0);
      await expect(page.locator('[data-testid="core-fix-guidance"]')).toBeVisible();
      await expect(page.locator(".recovery-card button.dismiss-btn")).toHaveCount(0);
      await expect(page.locator("ol.timeline li:has-text('INGESTION')").first()).toHaveAttribute("data-state", "pending");

      // Capture paused run_id from /api/state
      const pausedState1 = await page.evaluate(async () => {
        const boot = (window as unknown as { __LAE_BOOTSTRAP__?: { token: string } }).__LAE_BOOTSTRAP__;
        const r = await fetch("/api/state", { headers: { "X-LAE-Token": boot?.token || "" } });
        return r.json();
      });
      const pausedRunId1 = String(pausedState1?.paused_run?.run_id || "");
      expect(pausedRunId1).toMatch(/^run-/);

      // 2) Restore Core -> click Retry in UI -> Approve -> verify passed audit links resumed_from_run_id
      restoreCore();
      await retryBtn.click();
      await expect(page.locator(".proposal-content")).toBeVisible({ timeout: 20000 });
      const retryRunId = ((await page.locator(".run-id-label code").textContent()) || "").trim();
      expect(retryRunId).toBeTruthy();
      expect(retryRunId).not.toBe(pausedRunId1);

      await page.locator("button.btn.approve").first().click();
      await expect(page.locator("ol.timeline li:has-text('AUDIT'), ol.timeline li:has-text('Audit')").first()).toHaveAttribute("data-state", "completed", {
        timeout: 15000,
      });

      const passedPath = path.join(info.audit_dir, "passed", "audit.jsonl");
      const retryLines: Record<string, unknown>[] = fs
        .readFileSync(passedPath, "utf-8")
        .trim()
        .split("\n")
        .map((l) => JSON.parse(l) as Record<string, unknown>);
      const retryRec = retryLines.find((r) => r.run_id === retryRunId);
      expect(retryRec).toBeDefined();
      expect(retryRec?.resumed_from_run_id).toBe(pausedRunId1);

      // 3) Path-configuration pause (temporarily remove staging_dir after backing up any staged .md files) -> UI must show path-config guidance + Retry / Stop Run (NO #fix-input, NO Fix & Resume) -> restore staging_dir -> Retry -> Approve
      const stagingBackupDir = path.join(tempTestDir, "_e2e_staging_backup");
      fs.mkdirSync(stagingBackupDir, { recursive: true });
      const backedUpStaging: string[] = [];
      for (const f of fs.readdirSync(info.staging_dir)) {
        const src = path.join(info.staging_dir, f);
        if (fs.statSync(src).isFile()) {
          fs.writeFileSync(path.join(stagingBackupDir, f), fs.readFileSync(src, "utf-8"), "utf-8");
          backedUpStaging.push(f);
        }
      }
      fs.rmSync(info.staging_dir, { recursive: true, force: true });
      try {
        const pathPauseText =
          "Observation: People often share calm morning rituals and path configuration retry sequence repeats across notes.";
        await page.locator("#chat-composer-textarea").fill(pathPauseText);
        await page.locator("button.submit-btn").click();
        await expect(page.locator('[data-testid="path-config-fix-guidance"]')).toBeVisible({ timeout: 15000 });
        await expect(retryBtn).toBeVisible();
        await expect(stopBtn).toBeVisible();
        await expect(fixBtn).toHaveCount(0);
        await expect(page.locator("#fix-input")).toHaveCount(0);
      } finally {
        fs.mkdirSync(info.staging_dir, { recursive: true });
        for (const f of backedUpStaging) {
          const dst = path.join(info.staging_dir, f);
          const src = path.join(stagingBackupDir, f);
          if (fs.existsSync(src)) {
            fs.writeFileSync(dst, fs.readFileSync(src, "utf-8"), "utf-8");
          }
        }
        fs.rmSync(stagingBackupDir, { recursive: true, force: true });
      }

      const pausedState2 = await page.evaluate(async () => {
        const boot = (window as unknown as { __LAE_BOOTSTRAP__?: { token: string } }).__LAE_BOOTSTRAP__;
        const r = await fetch("/api/state", { headers: { "X-LAE-Token": boot?.token || "" } });
        return r.json();
      });
      const pausedRunId2 = String(pausedState2?.paused_run?.run_id || "");
      expect(pausedRunId2).toMatch(/^run-/);
      expect(pausedState2?.paused_run?.error_code).toBe("unsafe_path_boundary");
      expect(pausedState2?.paused_run?.recovery_options).toEqual(["retry", "stop"]);

      await retryBtn.click();
      await expect(page.locator(".proposal-content")).toBeVisible({ timeout: 20000 });
      const retryRunId2 = ((await page.locator(".run-id-label code").textContent()) || "").trim();
      expect(retryRunId2).toBeTruthy();
      expect(retryRunId2).not.toBe(pausedRunId2);

      await page.locator("button.btn.approve").first().click();
      await expect(page.locator("ol.timeline li:has-text('AUDIT'), ol.timeline li:has-text('Audit')").first()).toHaveAttribute("data-state", "completed", {
        timeout: 15000,
      });

      const retryLines2: Record<string, unknown>[] = fs
        .readFileSync(passedPath, "utf-8")
        .trim()
        .split("\n")
        .map((l) => JSON.parse(l) as Record<string, unknown>);
      const retryRec2 = retryLines2.find((r) => r.run_id === retryRunId2);
      expect(retryRec2).toBeDefined();
      expect(retryRec2?.resumed_from_run_id).toBe(pausedRunId2);
    } finally {
      restoreCore();
    }
  });

  test("BROKEN CORE RECOVERY: missing frontmatter pauses with file+header -> fix with BOM and no draft -> Retry passes pre-flight", async ({ page }) => {
    expect(serverInfo).not.toBeNull();
    const info = serverInfo!;
    expect(info.vault_dir).toBeTruthy();

    const coreDir = path.join(info.vault_dir!, "01 Core");
    const coreFiles = fs.readdirSync(coreDir).filter((f) => f.endsWith(".md"));
    expect(coreFiles.length).toBe(1);
    const coreFileName = coreFiles[0];
    const coreFilePath = path.join(coreDir, coreFileName);
    const originalCoreContent = fs.readFileSync(coreFilePath, "utf-8");

    try {
      const statePromise = page.waitForResponse(
        (resp) => resp.url().includes("/api/state") && resp.request().method() === "GET",
        { timeout: 15000 }
      );
      await page.goto(info.url);
      await statePromise;
      await expect(page.locator(".live-status-pill .live-dot.on")).toBeVisible({ timeout: 15000 });

      // Ensure Vault mode is active
      const vaultTabOk = page.locator("button.tab-vault.ok");
      if (!(await vaultTabOk.isVisible())) {
        const pickPromise = page.waitForResponse(
          (resp) => resp.url().includes("/api/folders/pick") && resp.request().method() === "POST",
          { timeout: 15000 }
        );
        await page.locator("button.tab-test").click();
        expect((await pickPromise).status()).toBe(200);
      }
      await expect(vaultTabOk).toBeVisible({ timeout: 15000 });

      // Break the Core note: remove YAML frontmatter completely
      fs.writeFileSync(coreFilePath, "# Core Research Anchor\n\nNo YAML frontmatter present.\n", "utf-8");

      const obsText =
        "Observation: People often share calm morning rituals and daily sequence repeats across community notes.";
      await page.locator("#chat-composer-textarea").fill(obsText);
      await page.locator("button.submit-btn").click();

      const coreMsg = page.locator('[data-testid="core-error-message"]');
      await expect(coreMsg).toBeVisible({ timeout: 15000 });
      await expect(coreMsg).toContainText("core_frontmatter_malformed");
      await expect(coreMsg).toContainText(`01 Core/${coreFileName}`);
      await expect(coreMsg).toContainText("canonical_type: Core");
      await expect(page.locator('[data-testid="core-fix-guidance"]')).toBeVisible();
      await expect(page.locator("#fix-input")).toHaveCount(0);
      await expect(page.locator(".safestop-card button").filter({ hasText: /Fix & Resume|اصلاح و ادامه/ })).toHaveCount(0);
      await expect(page.locator("ol.timeline li:has-text('INGESTION')").first()).toHaveAttribute("data-state", "pending");

      // Fix the Core file using UTF-8 BOM and omitting optional `draft` key
      fs.writeFileSync(
        coreFilePath,
        "\uFEFF---\ntitle: Repaired Core Anchor\ncanonical_type: Core\n---\n\n# Repaired Core Anchor\n\nCalm morning rituals strengthen reflective self-awareness.\n",
        "utf-8"
      );

      await page.locator(".safestop-card button").filter({ hasText: /Retry|تلاش مجدد/ }).click();
      await expect(page.locator(".proposal-content")).toBeVisible({ timeout: 20000 });
      await expect(page.locator("ol.timeline li:has-text('INGESTION')").first()).toHaveAttribute("data-state", "completed");

      // Cancel active review cleanly so subsequent tests start idle
      await page.evaluate(async () => {
        const boot = (window as unknown as { __LAE_BOOTSTRAP__?: { token: string } }).__LAE_BOOTSTRAP__;
        const hdr = { "X-LAE-Token": boot?.token || "", "Content-Type": "application/json" };
        const st = await fetch("/api/state", { headers: hdr }).then((r) => r.json());
        if (st?.active_run_id) {
          await fetch("/api/cancel", { method: "POST", headers: hdr, body: JSON.stringify({ run_id: st.active_run_id }) });
        }
      });
    } finally {
      fs.writeFileSync(coreFilePath, originalCoreContent, "utf-8");
    }
  });

  test("SUPERSESSION (F-04): paused R1 -> fix Core -> submit fresh R2 via Composer -> approve -> reload shows no stale R1 recovery card", async ({ page }) => {
    expect(serverInfo).not.toBeNull();
    const info = serverInfo!;
    expect(info.vault_dir).toBeTruthy();

    const coreDir = path.join(info.vault_dir!, "01 Core");
    const coreFiles = fs.readdirSync(coreDir).filter((f) => f.endsWith(".md"));
    expect(coreFiles.length).toBe(1);
    const coreFileName = coreFiles[0];
    const coreFilePath = path.join(coreDir, coreFileName);
    const originalCoreContent = fs.readFileSync(coreFilePath, "utf-8");

    try {
      const statePromise = page.waitForResponse(
        (resp) => resp.url().includes("/api/state") && resp.request().method() === "GET",
        { timeout: 15000 }
      );
      await page.goto(info.url);
      await statePromise;
      await expect(page.locator(".live-status-pill .live-dot.on")).toBeVisible({ timeout: 15000 });

      // Ensure no prior test left an active run awaiting human review
      await page.evaluate(async () => {
        const boot = (window as unknown as { __LAE_BOOTSTRAP__?: { token: string } }).__LAE_BOOTSTRAP__;
        const hdr = { "X-LAE-Token": boot?.token || "", "Content-Type": "application/json" };
        for (let i = 0; i < 30; i++) {
          const st = await fetch("/api/state", { headers: hdr }).then((r) => r.json());
          if (!st?.active_run_id) break;
          if (i === 0) {
            await fetch("/api/cancel", { method: "POST", headers: hdr, body: JSON.stringify({ run_id: st.active_run_id }) });
          }
          await new Promise((r) => setTimeout(r, 150));
        }
      });

      // Ensure Vault mode is active
      const vaultTabOk = page.locator("button.tab-vault.ok");
      if (!(await vaultTabOk.isVisible())) {
        const pickPromise = page.waitForResponse(
          (resp) => resp.url().includes("/api/folders/pick") && resp.request().method() === "POST",
          { timeout: 15000 }
        );
        await page.locator("button.tab-test").click();
        expect((await pickPromise).status()).toBe(200);
      }
      await expect(vaultTabOk).toBeVisible({ timeout: 15000 });

      // 1) Break Core -> submit R1 -> confirm paused_run in /api/state and recovery card visible
      fs.writeFileSync(coreFilePath, "# Broken Core Anchor\n\nNo frontmatter.\n", "utf-8");
      await page.locator("#chat-composer-textarea").fill(
        "Observation: First draft paused on broken Core before supersession by a fresh Composer submission."
      );
      await page.locator("button.submit-btn").click();
      await expect(page.locator(".safestop-card")).toBeVisible({ timeout: 15000 });

      const pausedState = await page.evaluate(async () => {
        const boot = (window as unknown as { __LAE_BOOTSTRAP__?: { token: string } }).__LAE_BOOTSTRAP__;
        const r = await fetch("/api/state", { headers: { "X-LAE-Token": boot?.token || "" } });
        return r.json();
      });
      const r1Id = String(pausedState?.paused_run?.run_id || "");
      expect(r1Id).toMatch(/^run-/);

      // 2) Restore Core -> submit brand-new R2 directly via Composer (do NOT click Retry or Stop)
      fs.writeFileSync(coreFilePath, originalCoreContent, "utf-8");
      await page.locator("#chat-composer-textarea").fill(
        "Observation: Second completely fresh note submitted via Composer that supersedes paused run one."
      );
      await page.locator("button.submit-btn").click();
      await expect(page.locator(".proposal-content")).toBeVisible({ timeout: 20000 });
      await expect(page.locator(".safestop-card")).toHaveCount(0);

      const r2Id = ((await page.locator(".run-id-label code").textContent()) || "").trim();
      expect(r2Id).toBeTruthy();
      expect(r2Id).not.toBe(r1Id);

      // Approve R2 and wait for audit completion
      await page.locator("button.btn.approve").first().click();
      await expect(page.locator("ol.timeline li:has-text('AUDIT'), ol.timeline li:has-text('Audit')").first()).toHaveAttribute("data-state", "completed", {
        timeout: 15000,
      });

      const afterState = await page.evaluate(async () => {
        const boot = (window as unknown as { __LAE_BOOTSTRAP__?: { token: string } }).__LAE_BOOTSTRAP__;
        const r = await fetch("/api/state", { headers: { "X-LAE-Token": boot?.token || "" } });
        return r.json();
      });
      expect(afterState?.paused_run).toBeNull();

      // 3) Reload page -> no stale R1 recovery card may reappear
      const reloadStatePromise = page.waitForResponse(
        (resp) => resp.url().includes("/api/state") && resp.request().method() === "GET",
        { timeout: 15000 }
      );
      await page.reload();
      await reloadStatePromise;
      await expect(page.locator(".live-status-pill .live-dot.on")).toBeVisible({ timeout: 15000 });
      await expect(page.locator(".safestop-card")).toHaveCount(0);
    } finally {
      fs.writeFileSync(coreFilePath, originalCoreContent, "utf-8");
    }
  });
});

test.describe("Folder Persistence Across Restart (Isolated Config)", () => {
  async function spawnWithDataDir(dataDir: string, unconfigured: boolean): Promise<{
    proc: child_process.ChildProcess;
    info: ServerInfo & { vector_db_dir?: string; config_dir?: string };
  }> {
    const harnessScript = path.resolve(WORKSPACE_ROOT, "tests/e2e/e2e_server_harness.py");
    const webRoot = path.resolve(WORKSPACE_ROOT, "frontend/dist");
    const args = [harnessScript, "--web-root", webRoot, "--data-dir", dataDir];
    if (unconfigured) args.push("--unconfigured");

    const proc = child_process.spawn(PYTHON_PATH, args, {
      cwd: WORKSPACE_ROOT,
      stdio: ["pipe", "pipe", "pipe"],
    });
    const info = await new Promise<ServerInfo & { vector_db_dir?: string; config_dir?: string }>((resolve, reject) => {
      let stdout = "";
      let stderr = "";
      const timer = setTimeout(() => {
        void terminateProcess(proc).finally(() =>
          reject(new Error(`Timeout waiting for isolated E2E server. Stderr: ${stderr}`))
        );
      }, 20000);
      proc.stdout?.on("data", (chunk: { toString(enc?: string): string }) => {
        stdout += chunk.toString("utf-8");
        for (const line of stdout.split("\n")) {
          if (line.startsWith("READY:")) {
            clearTimeout(timer);
            resolve(JSON.parse(line.slice(6)));
            return;
          }
        }
      });
      proc.stderr?.on("data", (chunk: { toString(enc?: string): string }) => {
        stderr += chunk.toString("utf-8");
      });
      proc.on("exit", (code) => {
        clearTimeout(timer);
        reject(new Error(`Isolated E2E server exited prematurely (${code}). Stderr: ${stderr}`));
      });
    });
    return { proc, info };
  }

  test("select vault, staging, audit, vector_db -> saves to isolated paths.local.yaml -> restart keeps all four", async ({ browser }) => {
    const dataDir = path.resolve(
      AUTHORIZED_TEST_OUTPUT_DIR,
      `.e2e_persist_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`
    );
    fs.mkdirSync(dataDir, { recursive: true });
    let activeProc: child_process.ChildProcess | null = null;
    try {
      // 1. Start fresh unconfigured server backed by isolated _e2e_config/paths.local.yaml
      const run1 = await spawnWithDataDir(dataDir, true);
      activeProc = run1.proc;
      expect(run1.info.config_dir).toBeTruthy();

      const ctx1 = await browser.newContext();
      await ctx1.addInitScript(() => {
        localStorage.setItem("lae-welcomed", "1");
        localStorage.setItem("lae-first-vault", "1");
        localStorage.setItem("lae-first-staging", "1");
        localStorage.setItem("lae-first-audit", "1");
        localStorage.setItem("lae-first-db", "1");
      });
      const page1 = await ctx1.newPage();
      await page1.goto(run1.info.url);

      // Initially unconfigured
      await expect(page1.locator("button.tab-staging")).toContainText("Not configured");
      await expect(page1.locator("button.tab-audits")).toContainText("Not configured");

      // Select all 4 folders via real UI controls
      await page1.locator("button.tab-test").click();
      await expect(page1.locator("button.tab-vault")).toContainText("synthetic_vault", { timeout: 10000 });

      await page1.locator("button.tab-staging").click();
      await expect(page1.locator("button.tab-staging")).toContainText("staging", { timeout: 10000 });

      await page1.locator("button.tab-audits").click();
      await expect(page1.locator("button.tab-audits")).toContainText("audit", { timeout: 10000 });

      await page1.locator("button.menu-btn", { hasText: /Database/i }).click();
      await page1.locator('button[role="menuitem"]', { hasText: /Database location/i }).click();
      await expect(page1.locator('button[role="menuitem"]', { hasText: /Database location/i })).toContainText("vector_db", { timeout: 10000 });

      await ctx1.close();

      // Verify isolated paths.local.yaml really saved all four entries
      const savedYamlPath = path.join(run1.info.config_dir!, "paths.local.yaml");
      expect(fs.existsSync(savedYamlPath)).toBe(true);
      const savedYaml = fs.readFileSync(savedYamlPath, "utf-8");
      expect(savedYaml).toContain("synthetic_vault");
      expect(savedYaml).toContain("staging");
      expect(savedYaml).toContain("audit");
      expect(savedYaml).toContain("vector_db");

      // 2. Restart server using the same isolated dataDir (keeps saved paths.local.yaml)
      await terminateProcess(run1.proc);
      activeProc = null;

      const run2 = await spawnWithDataDir(dataDir, true);
      activeProc = run2.proc;

      const ctx2 = await browser.newContext();
      await ctx2.addInitScript(() => {
        localStorage.setItem("lae-welcomed", "1");
        localStorage.setItem("lae-first-vault", "1");
        localStorage.setItem("lae-first-staging", "1");
        localStorage.setItem("lae-first-audit", "1");
        localStorage.setItem("lae-first-db", "1");
      });
      const page2 = await ctx2.newPage();
      await page2.goto(run2.info.url);

      // All four folders must reload from isolated paths.local.yaml after restart
      await expect(page2.locator("button.tab-vault")).toContainText("synthetic_vault", { timeout: 10000 });
      await expect(page2.locator("button.tab-staging")).toContainText("staging", { timeout: 10000 });
      await expect(page2.locator("button.tab-audits")).toContainText("audit", { timeout: 10000 });
      await page2.locator("button.menu-btn", { hasText: /Database/i }).click();
      await expect(page2.locator('button[role="menuitem"]', { hasText: /Database location/i })).toContainText("vector_db", { timeout: 10000 });

      await ctx2.close();
    } finally {
      if (activeProc) {
        await terminateProcess(activeProc);
      }
      await removeDirSafely(dataDir);
    }
  });
});
