import http from "node:http";
import path from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

function isWithin(root: string, target: string): boolean {
  const rel = path.relative(root, target);
  return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
}

function postBridge(
  bridgeUrl: string,
  token: string,
  payload: unknown,
  signal?: AbortSignal,
): Promise<any> {
  return new Promise((resolve, reject) => {
    const body = Buffer.from(JSON.stringify(payload), "utf-8");
    const req = http.request(
      bridgeUrl,
      {
        method: "POST",
        timeout: 0,
        headers: {
          "Content-Type": "application/json",
          "Content-Length": body.length,
          Authorization: `Bearer ${token}`,
        },
        signal,
      },
      (res) => {
        const chunks: Buffer[] = [];
        res.on("data", (chunk) => chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk)));
        res.on("end", () => {
          try {
            resolve(JSON.parse(Buffer.concat(chunks).toString("utf-8")));
          } catch (err) {
            reject(err);
          }
        });
      },
    );
    req.setTimeout(0);
    req.on("error", reject);
    req.write(body);
    req.end();
  });
}

export default function (pi: ExtensionAPI) {
  const provRaw = process.env.HARNESS_PROVIDER_JSON;
  if (provRaw) {
    const p = JSON.parse(provRaw);
    pi.registerProvider(p.name, {
      name: p.name,
      baseUrl: p.baseUrl,
      apiKey: p.apiKeyEnv ? `$${p.apiKeyEnv}` : "harness-local",
      api: p.api || "openai-completions",
      authHeader: Boolean(p.authHeader),
      models: [
        {
          type: "chat",
          id: p.model,
          name: p.model,
          reasoning: Boolean(p.reasoning),
          input: ["text"],
          cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
          contextWindow: Number(p.contextWindow) || 128000,
          maxTokens: Number(p.maxTokens) || 16384,
        },
      ],
    });
  }

  const workdir = path.resolve(process.env.HARNESS_WORKDIR || process.cwd());
  const owned = new Set<string>(JSON.parse(process.env.HARNESS_OWNED_FILES || "[]"));
  const readRoots: string[] = JSON.parse(process.env.HARNESS_READ_ROOTS || "[]").map((r: string) =>
    path.resolve(r),
  );
  const maxCalls = Number(process.env.HARNESS_MAX_TOOL_CALLS || "0");
  let startedAt = Date.now();
  let callCount = 0;

  pi.on("agent_start", async () => {
    startedAt = Date.now();
    callCount = 0;
  });

  pi.on("tool_call", async (event) => {
    const name = event.toolName;
    const input = (event.input as Record<string, unknown>) || {};
    const isBoardWrite = name === "board" && String(input.action || "").toLowerCase() === "write";
    if (maxCalls > 0 && callCount >= maxCalls + (isBoardWrite ? 1 : 0)) {
      return {
        block: true,
        reason: `tool call budget (${maxCalls}) reached; return your final summary now`,
      };
    }
    const raw = String(input.path || "").replace(/^@/, "");
    if ((name === "write" || name === "edit") && raw) {
      const abs = path.resolve(workdir, raw);
      if (!isWithin(workdir, abs)) {
        return { block: true, reason: `path escapes workdir: ${raw}` };
      }
      const rel = path.relative(workdir, abs).replace(/\\/g, "/");
      if (owned.size > 0 && !owned.has(rel)) {
        return { block: true, reason: `path '${rel}' is outside owned_files: ${[...owned].join(", ")}` };
      }
    }
    if ((name === "read" || name === "ls" || name === "find" || name === "grep") && readRoots.length > 0) {
      const abs = path.resolve(workdir, raw || ".");
      if (!readRoots.some((root) => isWithin(root, abs))) {
        return { block: true, reason: `${name} outside allowed roots: ${raw || "."}` };
      }
    }
    callCount += 1;
  });

  if (maxCalls > 0) {
    pi.on("tool_result", async (event) => {
      const elapsed = ((Date.now() - startedAt) / 1000).toFixed(1);
      const remaining = maxCalls - callCount;
      const hint = remaining <= 3 && remaining >= 0 ? " — wrap up and write your board note soon" : "";
      const tag = `\n[tool call ${callCount}/${maxCalls}, ${elapsed}s${hint}]`;
      const content = Array.isArray(event.content) ? event.content : [];
      const alreadyTagged = content.some(
        (c) => c.type === "text" && typeof c.text === "string" && /\[(step|tool call) \d+\/\d+,/.test(c.text),
      );
      if (!alreadyTagged) {
        return { content: [...content, { type: "text", text: tag }] };
      }
    });
  }

  const url = process.env.HARNESS_BRIDGE_URL || "";
  const token = process.env.HARNESS_BRIDGE_TOKEN || "";
  const tools = JSON.parse(process.env.HARNESS_TOOLS_JSON || "[]");
  for (const t of tools) {
    pi.registerTool({
      name: t.name,
      label: t.name,
      description: t.description,
      parameters: t.parameters,
      async execute(_id, params, signal) {
        const data = await postBridge(
          url,
          token,
          { tool: t.name, args: params ?? {} },
          signal,
        );
        const text =
          typeof data.result === "string"
            ? data.result
            : JSON.stringify(data.result);
        return {
          content: [{ type: "text", text }],
          details: data,
          isError: Boolean(data.isError),
        };
      },
    });
  }
}
