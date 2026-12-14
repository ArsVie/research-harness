/**
 * swarm-types - The pure, Svelte-free half of the Research Harness swarm store.
 *
 * The gateway streams a linear event log; this module turns it into a projection with one
 * deterministic reducer (`reduceSwarmEvents`) so live streaming and the Graph Timeline
 * Scrubber replay through the exact same state machine. There are no runes, no DOM access
 * and no HTML here: everything is plain data, and the caller decides how to render it.
 */

/* -------------------------------------------------------------------------------------------- */
/* Types                                                                                        */
/* -------------------------------------------------------------------------------------------- */

export type SwarmTabId = 'overview' | 'board' | 'members' | 'graph';

export interface SwarmEvent {
	seq: number;
	id: string;
	ts: number;
	mono?: number;
	run_id: string;
	phase: string;
	agent: string;
	kind: string;
	data: Record<string, any>;
	parent_id?: string | null;
}

export interface SwarmTask {
	id: string;
	stage: string;
	title: string;
	owner: string;
	status: 'pending' | 'in_progress' | 'blocked' | 'done' | 'failed' | 'stale';
	depends_on: string[];
	attempt: number;
	artifact: string;
	notes: string;
}

export interface SwarmThread {
	name: string;
	role: string;
	state: 'running' | 'waiting' | 'done' | 'failed' | 'killed';
	owned_files: string[];
	task_id: string;
	tier: string;
	turns: number;
	errors: number;
	tokens?: number;
}

export interface SwarmStageAudit {
	stage: string;
	ok: boolean;
	deterministic_ok: boolean;
	violations: string[];
	warnings: string[];
	fix_prompt: string;
	llm_notes?: string;
	seq?: number;
	ts?: number;
}

export interface SwarmSpikeOutcome {
	spike_id: string;
	config: Record<string, unknown>;
	repro_key: string | null;
	exit_code: number;
	stdout: string;
	stderr: string;
	elapsed_ms: number;
	cached: boolean;
}

export interface SwarmSpike {
	seq: number;
	ts: number;
	spike_id: string;
	hypothesis: string;
	summary: string;
	outcomes: SwarmSpikeOutcome[];
}

export interface SwarmBoardSection {
	stage: string;
	section: string;
	chars: number;
}

export interface SwarmSnapshot {
	version: string;
	reason: string;
	files: string[];
}

export interface SwarmActivityPill {
	id: string;
	seq: number;
	ts: number;
	kind: string;
	label: string;
	detail: string;
	status: 'running' | 'ok' | 'warn' | 'block';
}

export interface SwarmChatEntry {
	id: string;
	seq: number;
	role: 'user' | 'orchestrator';
	text: string;
	thinking?: string;
	streaming?: boolean;
	pills: SwarmActivityPill[];
	validationWarnings?: string[];
}

export interface SwarmThreadEntry {
	id: string;
	seq: number;
	ts: number;
	kind: 'prompt' | 'text' | 'tool_call' | 'tool_result' | 'steer' | 'error';
	title: string;
	text: string;
	parent_id?: string | null;
	delivered?: string;
}

export interface SwarmBoardFeedItem {
	id: string;
	seq: number;
	ts: number;
	category: 'board' | 'audits' | 'spikes' | 'errors' | 'delegation' | 'snapshots';
	title: string;
	summary: string;
	badge?: string;
	ok?: boolean;
	spike?: SwarmSpike;
	stage?: string;
	section?: string;
}

export interface SwarmConfig {
	provider: string;
	model: string;
	thinking_effort: string;
	openai_base_url: string;
	openai_model: string;
	local_url: string;
	local_model: string;
	ollama_url: string;
	ollama_model: string;
	has_api_key: boolean;
	role_tiers: Record<string, string>;
	tier_models: Record<string, string>;
	tier_fast: string;
	tier_balanced: string;
	tier_deep: string;
	tier_efforts_raw: string;
	auto_rerun: boolean;
	llm_audit: boolean;
	enable_web_search: boolean;
	enable_friction_audit: boolean;
	max_reruns?: number;
	max_qa_impl_cycles?: number;
	max_steps?: number;
	max_expert_tool_calls?: number;
	role_tool_budgets?: Record<string, number>;
	role_tool_budgets_raw?: string;
	roots: string[];
}

export interface SwarmEdge {
	from: string;
	to: string;
	stage: string;
	kind: 'delegate' | 'audit';
	ok?: boolean;
}

export interface CausalLink {
	id: string;
	seq: number;
	kind: string;
	phase: string;
	agent: string;
}

export interface SwarmPhase {
	status: 'pending' | 'running' | 'ok' | 'failed';
	attempts: number;
	agent: string;
}

export interface SwarmProjection {
	goal: string;
	startedAtTs: number | null;
	lastTs: number | null;
	currentPhase: string;
	phases: Record<string, { status: string; attempts: number; agent: string }>;
	artifacts: Record<string, string>;
	activeAgents: string[];
	eventsById: Record<string, SwarmEvent>;
	tasks: SwarmTask[];
	threads: Record<string, SwarmThread>;
	stageAudits: Record<string, SwarmStageAudit>;
	spikes: SwarmSpike[];
	snapshots: SwarmSnapshot[];
	pendingRerun: Record<string, any> | null;
	steers: number;
	reruns: number;
	errors: Array<Record<string, any>>;
	tokens: { input: number; output: number; total: number };
	chatMessages: SwarmChatEntry[];
	threadTranscripts: Record<string, SwarmThreadEntry[]>;
	boardFeed: SwarmBoardFeedItem[];
	edges: SwarmEdge[];
}

/* -------------------------------------------------------------------------------------------- */
/* Small, pure helpers                                                                          */
/* -------------------------------------------------------------------------------------------- */

const STAGES = ['planning', 'prd', 'spec', 'implementation', 'qa'] as const;

function baseName(path: string): string {
	const clean = String(path || '').replace(/\\/g, '/');
	return clean.slice(clean.lastIndexOf('/') + 1);
}

function tokenPair(stats: any): { input: number; output: number } {
	if (!stats || typeof stats !== 'object') return { input: 0, output: 0 };
	const t = stats.tokens && typeof stats.tokens === 'object' ? stats.tokens : stats;
	const input = Number(t.input ?? t.input_tokens ?? 0);
	const output = Number(t.output ?? t.output_tokens ?? 0);
	return {
		input: Number.isFinite(input) ? input : 0,
		output: Number.isFinite(output) ? output : 0
	};
}

function newThread(name: string, role: string): SwarmThread {
	return {
		name,
		role,
		state: 'waiting',
		owned_files: [],
		task_id: '',
		tier: role === 'orchestrator' || role === 'auditor' ? 'deep' : '',
		turns: 0,
		errors: 0
	};
}

function toolLabel(name: string, args: any): string {
	switch (name) {
		case 'spawn_expert':
			return `Spawn ${String(args?.role || args?.name || 'expert')}`;
		case 'save_artifact':
			return `Save ${String(args?.stage || args?.name || 'artifact')}`;
		case 'audit_stage':
			return `Audit ${String(args?.stage || 'stage')}`;
		case 'run_spike':
			return `Spike ${String(args?.hypothesis || args?.name || '')}`.trim();
		case 'board_write':
			return `Board ${String(args?.stage || '')}/${String(args?.section || '')}`.trim();
		case 'task_create':
		case 'task_update':
			return `${name.replace('_', ' ')} ${String(args?.id || '')}`.trim();
		default:
			return name;
	}
}

function toolDetail(name: string, args: any): string {
	if (!args || typeof args !== 'object') return '';
	const order: Record<string, string[]> = {
		spawn_expert: ['role', 'name'],
		save_artifact: ['stage', 'path'],
		audit_stage: ['stage'],
		run_spike: ['hypothesis', 'repro_key'],
		board_write: ['stage', 'section'],
		task_create: ['id', 'stage', 'title'],
		task_update: ['id', 'status']
	};
	const keys = order[name] || ['name', 'path', 'stage', 'id'];
	const parts: string[] = [];
	for (const key of keys) {
		const value = args[key];
		if (value === undefined || value === null || value === '') continue;
		parts.push(String(value));
	}
	if (parts.length) return parts.join(' · ');
	const json = JSON.stringify(args);
	return json.length > 120 ? `${json.slice(0, 117)}…` : json;
}

function toolResultStatus(text: any): 'ok' | 'warn' | 'block' {
	if (typeof text === 'string') {
		try {
			const parsed = JSON.parse(text);
			if (parsed && typeof parsed === 'object' && parsed.ok === false) return 'block';
		} catch {
			/* plain text result: treat as ok */
		}
	}
	return 'ok';
}

/* -------------------------------------------------------------------------------------------- */
/* Pure deterministic replay reducer                                                            */
/* -------------------------------------------------------------------------------------------- */

export function reduceSwarmEvents(
	events: SwarmEvent[],
	upToSeq: number | null = null
): SwarmProjection {
	const slice =
		upToSeq == null ? events : events.filter((e) => (e.seq ?? 0) <= (upToSeq as number));

	const eventsById: Record<string, SwarmEvent> = {};
	const tasksById: Record<string, SwarmTask> = {};
	const threads: Record<string, SwarmThread> = {
		orchestrator: newThread('orchestrator', 'orchestrator'),
		auditor: newThread('auditor', 'auditor')
	};
	const stageAudits: Record<string, SwarmStageAudit> = {};
	const spikes: SwarmSpike[] = [];
	const snapshots: SwarmSnapshot[] = [];
	const errors: Array<Record<string, any>> = [];
	const chatMessages: SwarmChatEntry[] = [];
	const threadTranscripts: Record<string, SwarmThreadEntry[]> = {};
	const boardFeed: SwarmBoardFeedItem[] = [];
	const edges: SwarmEdge[] = [];
	const active = new Set<string>();
	const phases: Record<string, SwarmPhase> = {};
	const artifacts: Record<string, string> = {};

	for (const stage of STAGES) phases[stage] = { status: 'pending', attempts: 0, agent: '' };

	let goal = '';
	let startedAtTs: number | null = null;
	let lastTs: number | null = null;
	let currentPhase = '';
	let pendingRerun: Record<string, any> | null = null;
	let steers = 0;
	let reruns = 0;
	const tokens = { input: 0, output: 0, total: 0 };
	const threadTokens: Record<string, { input: number; output: number }> = {};
	let openOrch: SwarmChatEntry | null = null;
	let turnIndex = -1;
	let auditorCountedTurn = -1;

	// Pre-scan: turn ownership per event plus the stages that have a real `stage/audit`
	// in each turn. The latter lets an `audit/verdict` be suppressed deterministically even
	// when it arrives before the matching `stage/audit` in the stream.
	const turnAt: number[] = [];
	let scanTurn = -1;
	for (const ev of slice) {
		if (ev.kind === 'turn/start') scanTurn += 1;
		turnAt.push(scanTurn);
	}
	const stageAuditTurnKeys = new Set<string>();
	for (let i = 0; i < slice.length; i += 1) {
		if (slice[i].kind !== 'stage/audit') continue;
		const d = slice[i].data || {};
		const stage = String(d.stage || slice[i].phase || '');
		if (stage) stageAuditTurnKeys.add(`${turnAt[i]}:${stage}`);
	}

	const ensureThread = (name: string, role = ''): SwarmThread => {
		if (!threads[name]) threads[name] = newThread(name, role);
		else if (role && !threads[name].role) threads[name].role = role;
		return threads[name];
	};

	const transcript = (agent: string): SwarmThreadEntry[] => {
		const key = agent || 'orchestrator';
		if (!threadTranscripts[key]) threadTranscripts[key] = [];
		return threadTranscripts[key];
	};

	// Read through a closure so control-flow analysis cannot pin `openOrch` to its
	// initial `null` (the reducer mutates it from nested helpers).
	const readOpenOrch = (): SwarmChatEntry | null => openOrch;

	const latestOrch = (): SwarmChatEntry | null => {
		for (let i = chatMessages.length - 1; i >= 0; i -= 1) {
			if (chatMessages[i].role === 'orchestrator') return chatMessages[i];
		}
		return null;
	};

	const newOrchEntry = (ev: SwarmEvent): SwarmChatEntry => {
		if (openOrch) openOrch.streaming = false;
		const entry: SwarmChatEntry = {
			id: `orch-${ev.id}`,
			seq: ev.seq ?? 0,
			role: 'orchestrator',
			text: '',
			streaming: true,
			pills: []
		};
		chatMessages.push(entry);
		openOrch = entry;
		return entry;
	};

	const orchTarget = (ev: SwarmEvent): SwarmChatEntry => {
		return openOrch ?? latestOrch() ?? newOrchEntry(ev);
	};

	const pushPill = (entry: SwarmChatEntry, pill: SwarmActivityPill): void => {
		entry.pills.push(pill);
	};

	const markToolPill = (ev: SwarmEvent, name: string, status: 'ok' | 'warn' | 'block') => {
		const target = openOrch ?? latestOrch();
		if (!target) return;
		for (let i = target.pills.length - 1; i >= 0; i -= 1) {
			const pill = target.pills[i];
			if (pill.kind === name && pill.status === 'running') {
				pill.status = status;
				pill.seq = ev.seq ?? pill.seq;
				return;
			}
		}
	};

	const upsertDelegateEdge = (agent: string, stage: string) => {
		const existing = edges.find(
			(e) => e.kind === 'delegate' && e.from === 'orchestrator' && e.to === agent
		);
		if (existing) {
			existing.stage = stage || existing.stage;
			return;
		}
		edges.push({ from: 'orchestrator', to: agent, stage, kind: 'delegate' });
	};

	const upsertAuditEdge = (stage: string, ok: boolean) => {
		const existing = edges.find(
			(e) => e.kind === 'audit' && e.from === 'auditor' && e.to === stage
		);
		if (existing) {
			existing.ok = ok;
			return;
		}
		edges.push({ from: 'auditor', to: stage, stage, kind: 'audit', ok });
	};

	for (let index = 0; index < slice.length; index += 1) {
		const ev = slice[index];
		const kind = ev.kind || '';
		const phase = ev.phase || '';
		const agent = ev.agent || '';
		const d = ev.data || {};

		if (ev.id) eventsById[ev.id] = ev;
		if (ev.ts) lastTs = ev.ts;
		if (startedAtTs === null && ev.ts) startedAtTs = ev.ts;
		turnIndex = turnAt[index];

		switch (kind) {
			case 'turn/start': {
				if (!goal && d.message) goal = String(d.message);
				if (d.mode === 'task') pendingRerun = null;
				chatMessages.push({
					id: `user-${ev.id}`,
					seq: ev.seq ?? 0,
					role: 'user',
					text: String(d.message || ''),
					pills: []
				});
				openOrch = null;
				auditorCountedTurn = -1;
				break;
			}
			case 'turn/end': {
				active.clear();
				for (const entry of chatMessages) {
					if (entry.role === 'orchestrator') entry.streaming = false;
				}
				if (threads.orchestrator?.state === 'running') {
					threads.orchestrator.state = 'waiting';
				}
				openOrch = null;
				break;
			}
			case 'phase/start': {
				if (!phase) break;
				const p = (phases[phase] ??= { status: 'pending', attempts: 0, agent: '' });
				p.status = 'running';
				p.attempts += 1;
				p.agent = agent || p.agent;
				currentPhase = phase;
				break;
			}
			case 'phase/end': {
				if (!phase) break;
				const p = (phases[phase] ??= { status: 'pending', attempts: 0, agent: '' });
				p.status = d.ok === false ? 'failed' : 'ok';
				if (currentPhase === phase) currentPhase = '';
				break;
			}
			case 'agent/start': {
				if (agent) active.add(agent);
				const tier = String(d.tier || '');
				if (agent === 'orchestrator') {
					const th = ensureThread('orchestrator', 'orchestrator');
					th.state = 'running';
					th.role = 'orchestrator';
					th.tier = tier || 'deep';
					th.turns += 1;
					newOrchEntry(ev);
				} else if (agent === 'auditor') {
					const th = ensureThread('auditor', 'auditor');
					th.state = 'running';
					th.role = 'auditor';
					th.tier = tier || 'deep';
					th.turns += 1;
					auditorCountedTurn = turnIndex;
				} else if (agent) {
					const th = ensureThread(agent, String(d.role || phase || ''));
					th.state = 'running';
					if (tier) th.tier = tier;
					th.turns += 1;
					transcript(agent).push({
						id: `prompt-${ev.id}`,
						seq: ev.seq ?? 0,
						ts: ev.ts ?? 0,
						kind: 'prompt',
						title: String(d.role || phase || 'prompt'),
						text: String(d.prompt || ''),
						parent_id: ev.parent_id ?? null
					});
					upsertDelegateEdge(agent, phase);
				}
				break;
			}
			case 'thinking': {
				const text = String(d.text || '');
				if (agent === 'orchestrator' && text) {
					const entry = openOrch ?? newOrchEntry(ev);
					entry.thinking = (entry.thinking || '') + text;
					entry.streaming = true;
				}
				break;
			}
			case 'chunk': {
				const text = String(d.text || '');
				if (agent === 'orchestrator') {
					const entry = openOrch ?? newOrchEntry(ev);
					entry.text += text;
					entry.streaming = true;
				} else if (agent) {
					const list = transcript(agent);
					const last = list[list.length - 1];
					if (
						last &&
						last.kind === 'text' &&
						(last.parent_id ?? null) === (ev.parent_id ?? null)
					) {
						last.text += text;
					} else {
						list.push({
							id: `chunk-${ev.id}`,
							seq: ev.seq ?? 0,
							ts: ev.ts ?? 0,
							kind: 'text',
							title: 'assistant',
							text,
							parent_id: ev.parent_id ?? null
						});
					}
				}
				break;
			}
			case 'tool/call': {
				const name = String(d.name || 'tool');
				if (agent === 'orchestrator') {
					const entry = orchTarget(ev);
					const interim = entry.text.trim();
					if (interim) {
						pushPill(entry, {
							id: `note-${ev.id}`,
							seq: ev.seq ?? 0,
							ts: ev.ts ?? 0,
							kind: 'note',
							label: interim.length > 90 ? `${interim.slice(0, 89)}…` : interim,
							detail: interim,
							status: 'ok'
						});
						entry.text = '';
					}
					if (entry.thinking && !entry.thinking.endsWith('\n\n')) {
						entry.thinking += '\n\n';
					}
					pushPill(entry, {
						id: `pill-${ev.id}`,
						seq: ev.seq ?? 0,
						ts: ev.ts ?? 0,
						kind: name,
						label: toolLabel(name, d.args),
						detail: toolDetail(name, d.args),
						status: 'running'
					});
				} else if (agent) {
					transcript(agent).push({
						id: `call-${ev.id}`,
						seq: ev.seq ?? 0,
						ts: ev.ts ?? 0,
						kind: 'tool_call',
						title: name,
						text: JSON.stringify(d.args ?? {}, null, 2),
						parent_id: ev.parent_id ?? null
					});
				}
				break;
			}
			case 'tool/result': {
				const name = String(d.name || 'tool');
				if (agent === 'orchestrator') {
					markToolPill(ev, name, toolResultStatus(d.text));
				} else if (agent) {
					transcript(agent).push({
						id: `result-${ev.id}`,
						seq: ev.seq ?? 0,
						ts: ev.ts ?? 0,
						kind: 'tool_result',
						title: name,
						text: typeof d.text === 'string' ? d.text : JSON.stringify(d.text ?? ''),
						parent_id: ev.parent_id ?? null
					});
				}
				break;
			}
			case 'agent/end': {
				if (agent) active.delete(agent);
				const { input, output } = tokenPair(d.stats);
				const tokTotal = input + output;
				const key = agent || 'orchestrator';
				if (tokTotal > 0) {
					const prev = threadTokens[key] ?? { input: 0, output: 0 };
					threadTokens[key] = {
						input: Math.max(prev.input, input),
						output: Math.max(prev.output, output)
					};
					let sumIn = 0;
					let sumOut = 0;
					for (const pair of Object.values(threadTokens)) {
						sumIn += pair.input;
						sumOut += pair.output;
					}
					tokens.input = sumIn;
					tokens.output = sumOut;
					tokens.total = sumIn + sumOut;
				}
				if (agent === 'orchestrator') {
					const current = readOpenOrch();
					if (current) {
						current.streaming = false;
						openOrch = null;
					}
					const th = ensureThread('orchestrator', 'orchestrator');
					th.state = 'waiting';
					if (tokTotal > 0) th.tokens = Math.max(th.tokens ?? 0, tokTotal);
				} else if (agent === 'auditor') {
					const th = ensureThread('auditor', 'auditor');
					th.state = 'done';
					if (tokTotal > 0) th.tokens = Math.max(th.tokens ?? 0, tokTotal);
				} else if (agent) {
					const th = ensureThread(agent);
					th.state = 'waiting';
					if (tokTotal > 0) th.tokens = Math.max(th.tokens ?? 0, tokTotal);
				}
				break;
			}
			case 'thread/state': {
				const name = String(d.name || agent || '');
				if (!name) break;
				const th = ensureThread(name, String(d.role || ''));
				if (d.role) th.role = String(d.role);
				if (d.state) th.state = d.state as SwarmThread['state'];
				if ('owned_files' in d) th.owned_files = Array.isArray(d.owned_files) ? [...d.owned_files] : [];
				if (d.task_id) th.task_id = String(d.task_id);
				if (d.tier) th.tier = String(d.tier);
				if ('turns' in d) th.turns = Number(d.turns) || 0;
				if (d.state === 'running') active.add(name);
				else active.delete(name);
				break;
			}
			case 'task/create': {
				const id = String(d.id || '');
				if (!id) break;
				tasksById[id] = {
					id,
					stage: String(d.stage || phase || ''),
					title: String(d.title || ''),
					owner: String(d.owner || agent || ''),
					status: String(d.status || 'pending') as SwarmTask['status'],
					depends_on: Array.isArray(d.depends_on) ? [...d.depends_on] : [],
					attempt: Number(d.attempt || 1) || 1,
					artifact: String(d.artifact || ''),
					notes: String(d.notes || '')
				};
				break;
			}
			case 'task/update': {
				const id = String(d.id || '');
				const task = id ? tasksById[id] : undefined;
				if (!task) break;
				const mutable = task as unknown as Record<string, string>;
				for (const key of ['status', 'owner', 'artifact', 'stage', 'title'] as const) {
					if (d[key]) mutable[key] = String(d[key]);
				}
				if (d.attempt !== undefined && d.attempt !== null) task.attempt = Number(d.attempt) || task.attempt;
				if (d.notes) task.notes = String(d.notes);
				break;
			}
			case 'artifact': {
				const path = String(d.path || '');
				const name = String(d.name || baseName(path));
				if (name) artifacts[name] = path;
				break;
			}
			case 'board/write': {
				const stage = String(d.stage || phase || '');
				const section = String(d.section || '');
				boardFeed.push({
					id: `board-${ev.id}`,
					seq: ev.seq ?? 0,
					ts: ev.ts ?? 0,
					category: 'board',
					title: `${stage}/${section}`,
					summary: `${Number(d.chars || 0)} chars`,
					badge: 'board',
					stage,
					section
				});
				break;
			}
			case 'stage/audit':
			case 'audit/verdict': {
				const stage = String(d.stage || phase || '');
				if (!stage) break;
				const deterministic_ok =
					kind === 'stage/audit'
						? Boolean(d.deterministic_ok)
						: d.deterministic_ok === undefined
							? true
							: Boolean(d.deterministic_ok);
				const ok = Boolean(d.ok);
				stageAudits[stage] = {
					stage,
					ok,
					deterministic_ok,
					violations: Array.isArray(d.violations) ? [...d.violations] : [],
					warnings: Array.isArray(d.warnings) ? [...d.warnings] : [],
					fix_prompt: String(d.fix_prompt || ''),
					llm_notes: d.llm_notes === undefined ? '' : String(d.llm_notes),
					seq: ev.seq,
					ts: ev.ts
				};
				upsertAuditEdge(stage, ok);

				const auditor = ensureThread('auditor', 'auditor');
				auditor.state = 'done';
				if (auditorCountedTurn !== turnIndex) {
					auditor.turns += 1;
					auditorCountedTurn = turnIndex;
				}

				// `Auditor._emit_stage()` sends both events for the same verdict; only the
				// `stage/audit` owns the pill and card so a turn never shows duplicates.
				const suppress =
					kind === 'audit/verdict' && stageAuditTurnKeys.has(`${turnIndex}:${stage}`);
				if (!suppress) {
					const badge = ok ? 'PASS' : 'BLOCK';
					const detBadge = deterministic_ok ? 'det PASS' : 'det BLOCK';
					pushPill(orchTarget(ev), {
						id: `auditpill-${ev.id}`,
						seq: ev.seq ?? 0,
						ts: ev.ts ?? 0,
						kind: 'audit_stage',
						label: `Audit ${stage}`,
						detail: `${detBadge} · ${badge}`,
						status: ok ? 'ok' : 'block'
					});
					const detailParts = [
						...(stageAudits[stage].violations || []),
						...(stageAudits[stage].warnings || [])
					];
					boardFeed.push({
						id: `audit-${ev.id}`,
						seq: ev.seq ?? 0,
						ts: ev.ts ?? 0,
						category: 'audits',
						title: `Audit ${stage}`,
						summary: detailParts.length ? detailParts.join('; ') : stageAudits[stage].fix_prompt || 'clean',
						badge,
						ok,
						stage
					});
				}

				if (kind === 'stage/audit' && d.ok && pendingRerun) {
					const from = (pendingRerun as Record<string, any>).from;
					if (from === stage || from === phase) pendingRerun = null;
				}
				break;
			}
			case 'spike': {
				const spike: SwarmSpike = {
					seq: ev.seq ?? 0,
					ts: ev.ts ?? 0,
					spike_id: String(d.spike_id || ''),
					hypothesis: String(d.hypothesis || ''),
					summary: String(d.summary || ''),
					outcomes: Array.isArray(d.outcomes) ? [...d.outcomes] : []
				};
				spikes.push(spike);
				if (phase) {
					const p = (phases[phase] ??= { status: 'pending', attempts: 0, agent: '' });
					p.status = 'ok';
					p.attempts += 1;
					p.agent = agent || 'experiment';
				}
				pushPill(orchTarget(ev), {
					id: `spikepill-${ev.id}`,
					seq: ev.seq ?? 0,
					ts: ev.ts ?? 0,
					kind: 'run_spike',
					label: `Spike ${spike.spike_id || ''}`.trim(),
					detail: spike.hypothesis || spike.summary,
					status: 'ok'
				});
				boardFeed.push({
					id: `spike-${ev.id}`,
					seq: ev.seq ?? 0,
					ts: ev.ts ?? 0,
					category: 'spikes',
					title: `Spike ${spike.spike_id || ''}`.trim(),
					summary: spike.summary || spike.hypothesis,
					badge: `${spike.outcomes.length} outcomes`,
					spike
				});
				break;
			}
			case 'snapshot': {
				const snap: SwarmSnapshot = {
					version: String(d.version || ''),
					reason: String(d.reason || ''),
					files: Array.isArray(d.files) ? [...d.files] : []
				};
				snapshots.push(snap);
				boardFeed.push({
					id: `snapshot-${ev.id}`,
					seq: ev.seq ?? 0,
					ts: ev.ts ?? 0,
					category: 'snapshots',
					title: `Snapshot ${snap.version}`,
					summary: snap.reason || `${snap.files.length} files`,
					badge: snap.version
				});
				break;
			}
			case 'rollback': {
				boardFeed.push({
					id: `rollback-${ev.id}`,
					seq: ev.seq ?? 0,
					ts: ev.ts ?? 0,
					category: 'snapshots',
					title: `Rollback ${String(d.version || '')}`.trim(),
					summary: String(d.reason || 'restored snapshot'),
					badge: String(d.version || '')
				});
				break;
			}
			case 'rerun/pending': {
				pendingRerun = { ...d };
				break;
			}
			case 'rerun': {
				reruns += 1;
				pendingRerun = null;
				break;
			}
			case 'rerun/approved':
			case 'rerun/declined': {
				pendingRerun = null;
				break;
			}
			case 'steer': {
				steers += 1;
				const target = String(d.target || agent || 'orchestrator');
				transcript(target).push({
					id: `steer-${ev.id}`,
					seq: ev.seq ?? 0,
					ts: ev.ts ?? 0,
					kind: 'steer',
					title: 'steer',
					text: String(d.message || ''),
					delivered: d.delivered === undefined ? undefined : String(d.delivered)
				});
				break;
			}
			case 'exception': {
				errors.push({
					id: ev.id,
					phase,
					agent,
					...d,
					parent_id: ev.parent_id ?? null
				});
				const name = agent || 'orchestrator';
				const th = threads[name];
				if (th) th.errors += 1;
				transcript(name).push({
					id: `error-${ev.id}`,
					seq: ev.seq ?? 0,
					ts: ev.ts ?? 0,
					kind: 'error',
					title: String(d.type || d.error || 'exception'),
					text: String(d.message || d.traceback || d.error || ''),
					parent_id: ev.parent_id ?? null
				});
				boardFeed.push({
					id: `error-${ev.id}`,
					seq: ev.seq ?? 0,
					ts: ev.ts ?? 0,
					category: 'errors',
					title: `Exception ${String(d.type || '')}`.trim(),
					summary: String(d.message || d.error || ''),
					badge: name,
					ok: false
				});
				break;
			}
			case 'response/validation': {
				if (d.ok === false) {
					const violations = Array.isArray(d.violations)
						? d.violations.map((v: unknown) => String(v))
						: [];
					if (!violations.length) violations.push('response validation failed');
					const entry = latestOrch();
					if (entry) {
						entry.validationWarnings = [...(entry.validationWarnings || []), ...violations];
					}
				}
				break;
			}
			default:
				break;
		}
	}

	// The virtual roster tracks live activity rather than the last historical state, so a
	// worker that vanished without an `agent/end` cannot leave the swarm pinned as busy.
	threads.orchestrator.state = active.has('orchestrator') ? 'running' : 'waiting';
	threads.auditor.state = active.has('auditor') ? 'running' : 'waiting';

	tokens.total = tokens.input + tokens.output;

	return {
		goal,
		startedAtTs,
		lastTs,
		currentPhase,
		phases,
		artifacts,
		activeAgents: [...active],
		eventsById,
		tasks: Object.values(tasksById),
		threads,
		stageAudits,
		spikes,
		snapshots,
		pendingRerun,
		steers,
		reruns,
		errors,
		tokens,
		chatMessages,
		threadTranscripts,
		boardFeed,
		edges
	};
}

/* -------------------------------------------------------------------------------------------- */
/* Causal chain walker                                                                          */
/* -------------------------------------------------------------------------------------------- */

/** Walk `parent_id` back to the root (guarding against cycles) and return root-first. */
export function causalChain(
	eventsById: Record<string, SwarmEvent>,
	eventId: string | null | undefined
): CausalLink[] {
	const out: CausalLink[] = [];
	const seen = new Set<string>();
	let cursor = eventId ? String(eventId) : '';
	while (cursor && !seen.has(cursor)) {
		seen.add(cursor);
		const ev = eventsById[cursor];
		if (!ev) break;
		out.push({ id: ev.id, seq: ev.seq ?? 0, kind: ev.kind, phase: ev.phase, agent: ev.agent });
		cursor = ev.parent_id ? String(ev.parent_id) : '';
	}
	return out.reverse();
}
