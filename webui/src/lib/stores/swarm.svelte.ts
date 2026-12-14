import {
	reduceSwarmEvents,
	type SwarmBoardSection,
	type SwarmConfig,
	type SwarmEvent,
	type SwarmSnapshot,
	type SwarmSpike,
	type SwarmStageAudit,
	type SwarmThread,
	type SwarmTabId
} from './swarm-types.ts';

export * from './swarm-types.ts';

export const GATEWAY_URL_STORAGE_KEY = 'harness.gatewayUrl';

export function gatewayBase(): string {
	if (typeof window === 'undefined') return '';
	try {
		const raw = window.localStorage.getItem(GATEWAY_URL_STORAGE_KEY) || '';
		return raw.trim().replace(/\/+$/, '');
	} catch {
		return '';
	}
}

export function gatewayUrl(path: string): string {
	const base = gatewayBase();
	const suffix = path.startsWith('/') ? path : `/${path}`;
	return `${base}${suffix}`;
}

const STREAM_ENDPOINT = '/api/stream?follow=true';

interface ArtifactsPayload {
	artifacts?: Record<string, string>;
	files?: string[];
	snapshots?: SwarmSnapshot[];
}

interface RosterEntry {
	name: string;
	phase: string;
	role_summary: string;
	parallel_allowed: boolean;
}

export class SwarmStore {

	connected = $state(false);
	loading = $state(false);
	error = $state<string | null>(null);
	runId = $state('');
	runs = $state<string[]>([]);
	runTitles = $state<Record<string, string>>({});
	isArchived = $state(false);
	pendingNewRun = $state(false);

	isPaneOpen = $state(typeof window !== 'undefined' ? window.innerWidth >= 1024 : true);
	activeTab = $state<SwarmTabId>('overview');
	boardMode = $state<'feed' | 'files'>('feed');
	boardFilesSection = $state<'board' | 'artifacts' | 'files'>('board');
	selectedArtifact = $state<string | null>(null);
	paneWidth = $state(460);
	selectedMember = $state<string | null>(null);
	selectedStage = $state<string | null>(null);
	scrubSeq = $state<number | null>(null);

	rawEvents = $state<SwarmEvent[]>([]);

	provider = $state('');
	model = $state('');
	roster = $state<RosterEntry[]>([]);
	boardSections = $state<SwarmBoardSection[]>([]);
	snapshots = $state<SwarmSnapshot[]>([]);
	serverThreads = $state<Record<string, SwarmThread>>({});
	serverStageAudits = $state<Record<string, SwarmStageAudit>>({});
	serverSpikes = $state<SwarmSpike[]>([]);
	metrics = $state<Record<string, any>>({});

	boardCache = $state<Record<string, string>>({});
	artifactsCache = $state<Record<string, string>>({});
	workdirFiles = $state<string[]>([]);
	filesCache = $state<Record<string, string>>({});
	selectedDiff = $state<{ version: string; text: string } | null>(null);
	frictionResult = $state<Record<string, any> | null>(null);

	autoRerun = $state(false);
	config = $state<SwarmConfig | null>(null);
	settingsOpen = $state(false);
	appearanceSettingsOpen = $state(false);
	runSearchOpen = $state(false);
	runSearchQuery = $state('');
	actionBusy = $state(false);
	gatewayUrlValue = $state(gatewayBase());

	private source: EventSource | null = null;
	private unloadBound = false;
	private readonly onUnload = () => this.disconnect();

	projection = $derived(reduceSwarmEvents(this.rawEvents, this.scrubSeq));
	maxSeq = $derived(
		this.rawEvents.length
			? Math.max(...this.rawEvents.map((e) => e.seq ?? 0), this.rawEvents.length)
			: 0
	);
	isReplaying = $derived(this.scrubSeq !== null);
	isBusy = $derived(!this.isArchived && !this.pendingNewRun && this.projection.activeAgents.length > 0);
	shortModel = $derived.by((): string => {
		const raw = (this.model || this.config?.model || '').trim();
		if (!raw) return '';
		const parts = raw.split('/').filter(Boolean);
		return parts[parts.length - 1] || raw;
	});
	mergedThreads = $derived.by((): Record<string, SwarmThread> => {
		if (this.isReplaying) return this.projection.threads;
		return { ...this.serverThreads, ...this.projection.threads };
	});
	mergedStageAudits = $derived.by((): Record<string, SwarmStageAudit> => {
		if (this.isReplaying) return this.projection.stageAudits;
		return { ...this.serverStageAudits, ...this.projection.stageAudits };
	});

	connect(): void {
		if (typeof window === 'undefined') return;
		this.disconnect();
		this.loading = true;
		this.error = null;
		this.bindUnload();
		try {
			const source = new EventSource(gatewayUrl(STREAM_ENDPOINT));
			this.source = source;
			source.onopen = () => {
				this.connected = true;
				this.loading = false;
				this.error = null;
			};
			source.onmessage = (message: MessageEvent<string>) => this.handleMessage(message.data);
			source.onerror = () => {
				this.connected = false;
				this.loading = false;
			};
		} catch (err) {
			this.source = null;
			this.connected = false;
			this.loading = false;
			this.error = err instanceof Error ? err.message : String(err);
		}
	}

	disconnect(): void {
		if (this.source) {
			this.source.close();
			this.source = null;
		}
		this.connected = false;
		this.loading = false;
	}

	setGatewayBase(url: string): void {
		const clean = (url || '').trim().replace(/\/+$/, '');
		this.gatewayUrlValue = clean;
		if (typeof window !== 'undefined') {
			try {
				if (clean) window.localStorage.setItem(GATEWAY_URL_STORAGE_KEY, clean);
				else window.localStorage.removeItem(GATEWAY_URL_STORAGE_KEY);
			} catch {

			}
		}
	}

	private bindUnload(): void {
		if (this.unloadBound || typeof window === 'undefined') return;
		window.addEventListener('beforeunload', this.onUnload);
		this.unloadBound = true;
	}

	private handleMessage(raw: string): void {
		let msg: any;
		try {
			msg = JSON.parse(raw);
		} catch {
			return;
		}
		if (!msg || typeof msg !== 'object') return;
		const kind = String(msg.kind || '');

		if (kind === 'snapshot' && (msg.state || msg.events)) {
			if (this.pendingNewRun) {
				this.hydrateStatePayload(msg.state || {}, true);
				return;
			}
			this.hydrateStatePayload(msg.state || {});
			this.rawEvents = Array.isArray(msg.events) ? (msg.events as SwarmEvent[]) : [];
			this.scrubSeq = null;
			void this.refreshArtifacts();
			return;
		}
		if (kind === 'run/active') {
			this.pendingNewRun = false;
			this.runId = String(msg.run_id || '');
			this.isArchived = false;
			this.rawEvents = [];
			this.serverThreads = {};
			this.serverStageAudits = {};
			this.serverSpikes = [];
			this.boardSections = [];
			this.snapshots = [];
			this.metrics = {};
			this.artifactsCache = {};
			this.workdirFiles = [];
			this.filesCache = {};
			this.frictionResult = null;
			this.boardCache = {};
			this.selectedDiff = null;
			this.scrubSeq = null;
			void this.refreshState();
			void this.refreshArtifacts();
			return;
		}
		if (kind === 'config/updated') {
			if (msg.config) this.applyConfigPayload(msg.config as SwarmConfig);
			return;
		}
		if (kind === 'config/auto') {
			this.autoRerun = Boolean(msg.auto_rerun);
			return;
		}

		// While staged on a blank New Run screen, ignore stray tail events from the previous run
		// until `run/active` announces the new run.
		if (this.pendingNewRun) return;

		const ev = msg as SwarmEvent;
		if (!ev.kind) return;
		const duplicate = this.rawEvents.some(
			(existing) =>
				(existing.id && ev.id && existing.id === ev.id) ||
				(ev.seq !== undefined && ev.seq !== null && existing.seq === ev.seq)
		);
		if (duplicate) return;
		const last = this.rawEvents[this.rawEvents.length - 1];
		if (
			last &&
			(ev.kind === 'chunk' || ev.kind === 'thinking') &&
			last.kind === ev.kind &&
			(last.agent || '') === (ev.agent || '') &&
			(last.parent_id ?? null) === (ev.parent_id ?? null)
		) {
			const merged: SwarmEvent = {
				...last,
				seq: ev.seq ?? last.seq,
				ts: ev.ts ?? last.ts,
				data: { ...(last.data || {}), text: `${last.data?.text || ''}${ev.data?.text || ''}` }
			};
			this.rawEvents = [...this.rawEvents.slice(0, -1), merged];
		} else {
			this.rawEvents = [...this.rawEvents, ev];
		}
		if (ev.kind === 'turn/start' && this.runId && !this.runTitles[this.runId]) {
			const msg = String(ev.data?.message || '').replace(/\s+/g, ' ').trim();
			if (msg) this.runTitles = { ...this.runTitles, [this.runId]: msg.slice(0, 80) };
		}
		if (ev.kind === 'board/write') {
			const d = ev.data || {};
			const stage = String(d.stage || ev.phase || '');
			const section = String(d.section || '');
			if (stage && section) {
				const next: SwarmBoardSection = {
					stage,
					section,
					chars: Number(d.chars || 0)
				};
				const idx = this.boardSections.findIndex(
					(s) => s.stage === stage && s.section === section
				);
				this.boardSections =
					idx >= 0
						? this.boardSections.map((s, i) => (i === idx ? next : s))
						: [...this.boardSections, next];
			}
		}
		if (
			ev.kind === 'artifact' ||
			ev.kind === 'rollback' ||
			ev.kind === 'snapshot' ||
			ev.kind === 'agent/end'
		) {
			void this.refreshArtifacts();
		}
		if (ev.kind === 'snapshot' || ev.kind === 'turn/end') {
			void this.refreshState();
		}
	}

	private applyConfigPayload(cfg: SwarmConfig): void {
		this.config = cfg;
		if ('provider' in cfg && cfg.provider) this.provider = String(cfg.provider);
		if (cfg.provider === 'local' && cfg.local_model) this.model = String(cfg.local_model);
		else if (cfg.provider === 'ollama' && cfg.ollama_model) this.model = String(cfg.ollama_model);
		else if (cfg.provider === 'command-code' && cfg.model) this.model = String(cfg.model);
		else if (cfg.openai_model || cfg.model) this.model = String(cfg.openai_model || cfg.model);
		if ('auto_rerun' in cfg) this.autoRerun = Boolean(cfg.auto_rerun);
	}

	hydrateStatePayload(payload: Record<string, any>, globalOnly = false): void {
		if (!payload || typeof payload !== 'object') return;

		const top = payload;
		const inner =
			payload.state && typeof payload.state === 'object'
				? (payload.state as Record<string, any>)
				: {};

		if (Array.isArray(top.runs)) this.runs = [...top.runs];
		if (top.run_titles && typeof top.run_titles === 'object') {
			this.runTitles = { ...this.runTitles, ...(top.run_titles as Record<string, string>) };
		}
		if ('provider' in top) this.provider = String(top.provider || '');
		if ('model' in top) this.model = String(top.model || '');
		if (Array.isArray(top.roster)) this.roster = [...(top.roster as RosterEntry[])];
		if ('auto_rerun' in top) this.autoRerun = Boolean(top.auto_rerun);
		if (top.config && typeof top.config === 'object') {
			this.config = top.config as SwarmConfig;
		}
		if (globalOnly) return;

		const runId = top.run_id ?? inner.run_id;
		if (runId !== undefined) this.runId = String(runId || '');
		if ('is_archived' in top) this.isArchived = Boolean(top.is_archived);
		if (Array.isArray(top.board)) this.boardSections = [...(top.board as SwarmBoardSection[])];
		const snapshots = top.snapshots ?? inner.snapshots;
		if (Array.isArray(snapshots)) this.snapshots = [...(snapshots as SwarmSnapshot[])];
		if (Array.isArray(top.spikes)) this.serverSpikes = [...(top.spikes as SwarmSpike[])];
		if (top.metrics && typeof top.metrics === 'object') this.metrics = top.metrics;
		const threads = top.threads ?? inner.threads;
		if (threads && typeof threads === 'object') {
			this.serverThreads = threads as Record<string, SwarmThread>;
		}
		if (top.stage_audits && typeof top.stage_audits === 'object') {
			this.serverStageAudits = top.stage_audits as Record<string, SwarmStageAudit>;
		}
	}

	private async requestJson<T>(path: string, init?: RequestInit): Promise<T> {
		const response = await fetch(gatewayUrl(path), {
			...init,
			headers: {
				'Content-Type': 'application/json',
				...(init?.headers ?? {})
			}
		});
		if (!response.ok) throw new Error(`${response.status} ${response.statusText}`);
		return (await response.json()) as T;
	}

	private async requestText(path: string, init?: RequestInit): Promise<string> {
		const response = await fetch(gatewayUrl(path), init);
		if (!response.ok) throw new Error(`${response.status} ${response.statusText}`);
		return await response.text();
	}

	private async guarded<T>(fn: () => Promise<T>): Promise<T | undefined> {
		this.actionBusy = true;
		this.error = null;
		try {
			return await fn();
		} catch (err) {
			this.error = err instanceof Error ? err.message : String(err);
			return undefined;
		} finally {
			this.actionBusy = false;
		}
	}

	private runPath(suffix: string): string {
		return `/runs/${encodeURIComponent(this.runId)}${suffix}`;
	}

	async refreshState(): Promise<void> {
		await this.guarded(async () => {
			const state = await this.requestJson<Record<string, any>>('/api/state');
			this.hydrateStatePayload(state);
		});
	}

	runLabel(id: string): string {
		return this.runTitles[id] || id;
	}

	rawFileUrl(path: string): string {
		if (!this.runId || !path) return '';
		const encoded = path
			.split('/')
			.map((seg) => encodeURIComponent(seg))
			.join('/');
		return gatewayUrl(this.runPath(`/raw/${encoded}`));
	}

	async revealWorkdirFile(path: string): Promise<void> {
		if (!this.runId || !path) return;
		await this.guarded(async () => {
			await this.requestJson(this.runPath('/reveal'), {
				method: 'POST',
				body: JSON.stringify({ path })
			});
		});
	}

	async refreshArtifacts(): Promise<void> {
		if (!this.runId) return;
		await this.guarded(async () => {
			const result = await this.requestJson<ArtifactsPayload>(
				this.runPath('/artifacts')
			);
			this.artifactsCache =
				result.artifacts && typeof result.artifacts === 'object' ? result.artifacts : {};
			this.workdirFiles = Array.isArray(result.files) ? result.files : [];
			if (Array.isArray(result.snapshots)) {
				this.snapshots = result.snapshots as SwarmSnapshot[];
			}
		});
	}

	async selectRun(id: string): Promise<void> {
		if (!id) return;
		this.pendingNewRun = false;
		await this.guarded(async () => {
			const state = await this.requestJson<Record<string, any>>('/api/select-run', {
				method: 'POST',
				body: JSON.stringify({ run_id: id })
			});
			this.hydrateStatePayload(state);
			this.rawEvents = [];
			this.scrubSeq = null;
			this.artifactsCache = {};
			this.workdirFiles = [];
			this.filesCache = {};
			this.frictionResult = null;
			this.boardCache = {};
			this.selectedDiff = null;
			this.connect();
		});
	}

	startNewRun(): void {
		this.pendingNewRun = true;
		this.runId = '';
		this.isArchived = false;
		this.rawEvents = [];
		this.serverThreads = {};
		this.serverStageAudits = {};
		this.serverSpikes = [];
		this.boardSections = [];
		this.snapshots = [];
		this.metrics = {};
		this.artifactsCache = {};
		this.workdirFiles = [];
		this.filesCache = {};
		this.boardCache = {};
		this.selectedDiff = null;
		this.selectedMember = null;
		this.selectedStage = null;
		this.selectedArtifact = null;
		this.scrubSeq = null;
		this.error = null;
	}

	async sendTurn(message: string): Promise<boolean> {
		const text = (message || '').trim();
		if (!text) return false;
		const isNew = this.pendingNewRun;
		await this.guarded(async () => {
			const result = await this.requestJson<{ run_id?: string }>('/api/turn', {
				method: 'POST',
				body: JSON.stringify({
					message: text,
					new_run: isNew || undefined,
					roots: this.config?.roots
				})
			});
			this.pendingNewRun = false;
			if (result.run_id) {
				this.runId = result.run_id;
				if (isNew && this.rawEvents.length === 0) {
					this.connect();
				}
			}
		});
		return this.error === null;
	}

	async steerThread(name: string, message: string): Promise<boolean> {
		const text = (message || '').trim();
		if (!text || !this.runId || !name) return false;
		await this.guarded(async () => {
			await this.requestJson(
				this.runPath(`/threads/${encodeURIComponent(name)}/steer`),
				{ method: 'POST', body: JSON.stringify({ message: text }) }
			);
		});
		return this.error === null;
	}

	async killThread(name: string): Promise<void> {
		if (!this.runId || !name) return;
		await this.guarded(async () => {
			await this.requestJson(
				this.runPath(`/threads/${encodeURIComponent(name)}/kill`),
				{ method: 'POST', body: JSON.stringify({}) }
			);
		});
	}

	async abort(target = 'active'): Promise<void> {
		if (!this.runId) return;
		await this.guarded(async () => {
			await this.requestJson(this.runPath('/abort'), {
				method: 'POST',
				body: JSON.stringify({ target })
			});
		});
	}

	async approveRerun(note = ''): Promise<void> {
		if (!this.runId) return;
		await this.guarded(async () => {
			await this.requestJson(this.runPath('/approve'), {
				method: 'POST',
				body: JSON.stringify({ note })
			});
		});
	}

	async declineRerun(): Promise<void> {
		if (!this.runId) return;
		await this.guarded(async () => {
			await this.requestJson(this.runPath('/decline'), {
				method: 'POST',
				body: JSON.stringify({})
			});
		});
	}

	async toggleAutoRerun(enabled: boolean): Promise<void> {
		await this.guarded(async () => {
			const target = this.runId || 'default';
			const result = await this.requestJson<{ auto_rerun?: boolean }>(
				`/runs/${encodeURIComponent(target)}/auto`,
				{ method: 'POST', body: JSON.stringify({ enabled }) }
			);
			this.autoRerun = result.auto_rerun === undefined ? enabled : Boolean(result.auto_rerun);
		});
	}

	async loadConfig(): Promise<void> {
		await this.guarded(async () => {
			const result = await this.requestJson<{ config?: SwarmConfig }>('/api/config');
			if (result.config) this.config = result.config;
		});
	}

	async saveConfig(patch: Record<string, any>): Promise<void> {
		await this.guarded(async () => {
			const result = await this.requestJson<{ config?: SwarmConfig }>('/api/config', {
				method: 'POST',
				body: JSON.stringify(patch ?? {})
			});
			if (result.config) this.applyConfigPayload(result.config);
		});
	}

	async loadBoardSection(stage: string, section: string): Promise<void> {
		if (!this.runId || !stage || !section) return;
		const key = `${stage}/${section}`;
		await this.guarded(async () => {
			const text = await this.requestText(
				this.runPath(
					`/board/${encodeURIComponent(stage)}/${encodeURIComponent(section)}`
				)
			);
			this.boardCache = { ...this.boardCache, [key]: text };
		});
	}

	async loadWorkdirFile(path: string): Promise<void> {
		if (!this.runId || !path) return;
		const encoded = path
			.split('/')
			.map((part) => encodeURIComponent(part))
			.join('/');
		await this.guarded(async () => {
			const text = await this.requestText(this.runPath(`/files/${encoded}`));
			this.filesCache = { ...this.filesCache, [path]: text };
		});
	}

	async loadDiff(version?: string): Promise<void> {
		if (!this.runId) return;
		const suffix = version ? `?version=${encodeURIComponent(version)}` : '';
		await this.guarded(async () => {
			const text = await this.requestText(this.runPath(`/diff${suffix}`));
			this.selectedDiff = { version: version || 'latest', text };
		});
	}

	async rollback(version: string): Promise<void> {
		if (!this.runId || !version) return;
		await this.guarded(async () => {
			await this.requestJson(this.runPath('/rollback'), {
				method: 'POST',
				body: JSON.stringify({ version })
			});
			await this.refreshArtifacts();
			await this.refreshState();
		});
	}

	async runFriction(): Promise<void> {
		if (!this.runId) return;
		await this.guarded(async () => {
			const res = await this.requestJson<Record<string, any>>(this.runPath('/friction'), {
				method: 'POST',
				body: JSON.stringify({})
			});
			this.frictionResult = res;
			await this.refreshState();
		});
	}

	openMember(name: string): void {
		this.activeTab = 'members';
		this.selectedMember = name;
		this.isPaneOpen = true;
	}

	openStage(stage: string): void {
		this.activeTab = 'overview';
		this.selectedStage = stage;
		this.isPaneOpen = true;
	}

	openArtifact(filename: string): void {
		this.activeTab = 'board';
		this.boardMode = 'files';
		this.boardFilesSection = 'artifacts';
		this.selectedArtifact = filename || null;
		this.isPaneOpen = true;
	}

	setScrubSeq(seq: number | null): void {
		if (seq === null || !Number.isFinite(seq) || this.maxSeq <= 0) {
			this.scrubSeq = null;
			return;
		}
		const max = this.maxSeq || seq;
		this.scrubSeq = Math.max(1, Math.min(max, Math.round(seq)));
	}

	jumpToLive(): void {
		this.scrubSeq = null;
	}

	togglePane(): void {
		this.isPaneOpen = !this.isPaneOpen;
	}

	setPaneWidth(w: number): void {
		if (!Number.isFinite(w)) return;
		this.paneWidth = Math.max(360, Math.min(680, Math.round(w)));
	}
}

export const swarmStore = new SwarmStore();
