import { expect, test } from "bun:test"
import { OtelHookPlugin } from "../plugin/opencode"
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"

test("native event contracts preserve sessions without closing recoverable errors", async () => {
  const payloads: Record<string, unknown>[] = []
  const shell = (_strings: TemplateStringsArray, ...inputs: Blob[]) => ({
    quiet() { return this },
    async nothrow() {
      if (inputs[0]) payloads.push(JSON.parse(await inputs[0].text()))
    },
  })
  const plugin = await OtelHookPlugin({ $: shell, directory: "/fixture" } as never)
  for (const event of [
    { type: "session.created", properties: { info: { id: "s1" } } },
    { type: "message.updated", properties: { info: { id: "m1", role: "user", sessionID: "s1" } } },
    { type: "session.compacted", properties: { sessionID: "s1" } },
    { type: "permission.asked", properties: { sessionID: "s1", id: "p1", permission: "bash", tool: { callID: "t1" } } },
    { type: "session.error", properties: { sessionID: "s1", error: { name: "APIError" } } },
    { type: "session.idle", properties: { sessionID: "s1" } },
    { type: "session.deleted", properties: { info: { id: "s1" } } },
  ]) await plugin.event!({ event } as never)
  expect(payloads.map(p => p.hook_event_name)).toEqual([
    "SessionStart", "UserPromptSubmit", "PostCompact", "PermissionRequest", "ErrorOccurred", "Stop", "SessionEnd",
  ])
  expect(payloads.every(p => p.session_id === "s1")).toBe(true)
  expect(payloads[1].event_id).toBe("m1")
  expect(payloads[3].tool_use_id).toBe("t1")
  expect(payloads[4].error).toEqual({ name: "APIError" })
})

test("telemetry failures do not reject native callbacks", async () => {
  let calls = 0
  const shell = () => {
    if (calls++ > 0) throw new Error("fixture transport failure")
    return { quiet() { return Promise.resolve() } }
  }
  const plugin = await OtelHookPlugin({ $: shell, directory: "/fixture" } as never)
  await expect(plugin.event!({ event: { type: "session.compacted", properties: { sessionID: "s1" } } } as never)).resolves.toBeUndefined()
})

test("permission replies retain request identity without forwarding content or deciding permissions", async () => {
  const payloads: Record<string, unknown>[] = []
  const shell = (_strings: TemplateStringsArray, ...inputs: Blob[]) => ({
    quiet() { return this },
    async nothrow() {
      if (inputs[0]) payloads.push(JSON.parse(await inputs[0].text()))
    },
  })
  const plugin = await OtelHookPlugin({ $: shell, directory: "/fixture" } as never)
  for (const reply of ["once", "always", "reject"]) {
    const result = await plugin.event!({ event: { type: "permission.replied", properties: {
      sessionID: "s1", requestID: "p1", reply, message: "PRIVATE_FIXTURE",
    } } } as never)
    expect(result).toBeUndefined()
  }
  await plugin.event!({ event: { type: "permission.replied", properties: {
    sessionID: "s1", permissionID: "legacy", response: "once",
  } } } as never)
  expect(payloads.map(p => p.permission_response)).toEqual(["once", "always", "reject", "once"])
  expect(payloads.map(p => p.permission_request_id)).toEqual(["p1", "p1", "p1", "legacy"])
  expect(payloads.every(p => p.hook_event_name === "PermissionReplied" && p.session_id === "s1")).toBe(true)
  expect(JSON.stringify(payloads)).not.toContain("PRIVATE_FIXTURE")
})


test.skipIf(process.platform === "win32")("real Bun shell sends exact stdin and keeps hook output private", async () => {
  const directory = await mkdtemp(join(tmpdir(), "opencode native-input-é-"))
  const output = join(directory, "observed.json")
  try {
    await writeFile(join(directory, "otel-hook"), `#!/bin/sh
if [ "$1" = "--help" ]; then exit 0; fi
cat > "$OTEL_HOOK_FIXTURE_OUTPUT"
printf 'PRIVATE_FIXTURE_PROTOCOL_OUTPUT\\n'
`, { mode: 0o700 })
    const event = { type: "session.error", properties: {
      sessionID: "native-input", error: { message: 'quote " slash \\ newline\né' },
    } }
    const source = `
      import { $ } from "bun";
      import { OtelHookPlugin } from ${JSON.stringify(new URL("../plugin/opencode.ts", import.meta.url).href)};
      const plugin = await OtelHookPlugin({ $: $.env({ ...process.env }), directory: ${JSON.stringify(directory)} });
      await plugin.event({ event: ${JSON.stringify(event)} });
    `
    const child = Bun.spawn([process.execPath, "-e", source], {
      env: {
        PATH: directory + ":" + (process.env.PATH ?? ""),
        OTEL_HOOK_FIXTURE_OUTPUT: output,
        BUN_BE_BUN: "1",
      },
      stdin: "ignore", stdout: "pipe", stderr: "pipe",
    })
    const [exit, stdout, stderr] = await Promise.all([
      child.exited, new Response(child.stdout).text(), new Response(child.stderr).text(),
    ])
    expect(exit).toBe(0)
    expect(stdout).toBe("")
    expect(stderr).toBe("")
    const payload = JSON.parse(await readFile(output, "utf8"))
    expect(payload.hook_event_name).toBe("ErrorOccurred")
    expect(payload.session_id).toBe("native-input")
    expect(payload.error).toEqual(event.properties.error)
  } finally {
    await rm(directory, { recursive: true, force: true })
  }
})
