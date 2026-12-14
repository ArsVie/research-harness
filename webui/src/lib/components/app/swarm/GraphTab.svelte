<script lang="ts">
	import { Badge } from '@ggml-org/llama-ui/ui/badge';
	import { Button } from '@ggml-org/llama-ui/ui/button';
	import { Pause, Play, Radio, SkipBack, SkipForward } from '@lucide/svelte';
	import { onDestroy } from 'svelte';
	import { swarmStore, type SwarmThread } from '#lib/stores/swarm.svelte.ts';

	const STAGES = ['planning', 'prd', 'spec', 'implementation', 'qa'] as const;

	const STAGE_ALIASES: Record<string, string> = { prd_spec: 'prd', research: 'planning' };
	const STAGE_LABELS: Record<string, string> = {
		planning: 'planning',
		prd: 'prd',
		spec: 'spec',
		implementation: 'implementation',
		qa: 'qa',
		auditor: 'auditor'
	};
	const TOP = 76;
	const ROW_H = 56;
	const HUB_X = 210;

	interface WorkerNode {
		name: string;
		stage: string;
		x: number;
		y: number;
		thread: SwarmThread;
	}

	interface StageNode {
		stage: string;
		y: number;
		audit?: { ok: boolean; deterministic_ok: boolean; violations: string[] };
	}

	let playing = $state(false);
	let timer: ReturnType<typeof setInterval> | null = null;

	const maxSeq = $derived(Math.max(1, swarmStore.maxSeq));
	const canScrub = $derived(swarmStore.maxSeq > 0);
	const scrubValue = $derived(swarmStore.scrubSeq ?? maxSeq);

	const graph = $derived.by(() => {
		const threads = Object.values(swarmStore.mergedThreads);
		const delegateStage = new Map<string, string>();
		for (const edge of swarmStore.projection.edges) {
			if (edge.kind === 'delegate') delegateStage.set(edge.to, edge.stage);
		}

		const groups = new Map<string, SwarmThread[]>(STAGES.map((stage) => [stage, []]));
		for (const thread of threads) {
			if (thread.name === 'orchestrator' || thread.name === 'auditor') continue;
			const delegated = delegateStage.get(thread.name) || '';
			const canonical = (value: string): string => {
				const resolved = STAGE_ALIASES[value] ?? value;
				return (STAGES as readonly string[]).includes(resolved) ? resolved : '';
			};
			const stage = canonical(delegated) || canonical(thread.role) || 'implementation';
			groups.get(stage)?.push(thread);
		}

		const stageNodes: StageNode[] = STAGES.map((stage, index) => ({
			stage,
			y: TOP + index * ROW_H,
			audit: swarmStore.mergedStageAudits[stage]
		}));

		const workers: WorkerNode[] = [];
		for (let index = 0; index < STAGES.length; index += 1) {
			const stage = STAGES[index];
			const list = groups.get(stage) ?? [];
			const gap = Math.min(80, 250 / Math.max(list.length, 1));
			list.forEach((thread, position) => {
				workers.push({
					name: thread.name,
					stage,
					x: 158 + (position + 0.5) * gap,
					y: TOP + index * ROW_H,
					thread
				});
			});
		}

		const auditorY = TOP + STAGES.length * ROW_H;
		const auditor = threads.find((thread) => thread.name === 'auditor') ?? null;
		return { stageNodes, workers, auditorY, auditor, height: auditorY + 36 };
	});

	function stateStroke(state: string): string {
		switch (state) {
			case 'running':
				return 'stroke-primary';
			case 'waiting':
				return 'stroke-[var(--fill-warning)]';
			case 'done':
				return 'stroke-[var(--fill-success)]';
			case 'failed':
				return 'stroke-[var(--fill-danger)]';
			default:
				return 'stroke-border';
		}
	}

	function stateFill(state: string): string {
		switch (state) {
			case 'running':
				return 'fill-primary';
			case 'waiting':
				return 'fill-[var(--fill-warning)]';
			case 'done':
				return 'fill-[var(--fill-success)]';
			case 'failed':
				return 'fill-[var(--fill-danger)]';
			default:
				return 'fill-muted-foreground';
		}
	}

	function shortName(name: string): string {
		return name.length > 12 ? `${name.slice(0, 11)}…` : name;
	}

	function activate(event: KeyboardEvent, action: () => void): void {
		if (event.key === 'Enter' || event.key === ' ') {
			event.preventDefault();
			action();
		}
	}

	function stop(): void {
		if (timer !== null) {
			clearInterval(timer);
			timer = null;
		}
		playing = false;
	}

	function togglePlay(): void {
		if (playing) {
			stop();
			return;
		}
		if (swarmStore.maxSeq === 0) return;
		if (swarmStore.scrubSeq === null) swarmStore.setScrubSeq(1);
		playing = true;
		timer = setInterval(() => {
			const current = swarmStore.scrubSeq ?? 1;
			if (current >= swarmStore.maxSeq) {
				stop();
				return;
			}
			swarmStore.setScrubSeq(current + 1);
		}, 250);
	}

	function step(delta: number): void {
		stop();
		if (swarmStore.maxSeq === 0) return;
		const current = swarmStore.scrubSeq ?? swarmStore.maxSeq;
		swarmStore.setScrubSeq(current + delta);
	}

	function scrubTo(value: number): void {
		stop();
		swarmStore.setScrubSeq(value);
	}

	function live(): void {
		stop();
		swarmStore.jumpToLive();
	}

	onDestroy(stop);
</script>

<div class="flex flex-col gap-2 p-3">
	<div class="w-full overflow-hidden rounded-md border border-border bg-card p-1">
		<svg
			class="block h-auto w-full"
			viewBox="0 0 420 {graph.height}"
			preserveAspectRatio="xMidYMid meet"
			role="img"
			aria-label="Team topology: orchestrator, worker stages and auditor verdicts"
		>

			{#each graph.stageNodes as stage (stage.stage)}
				<rect x="8" y={stage.y - 22} width="404" height="44" rx="8" class="fill-muted/40 stroke-border" stroke-width="1" />
			{/each}
			<rect x="8" y={graph.auditorY - 22} width="404" height="44" rx="8" class="fill-muted/40 stroke-border" stroke-width="1" />

			{#each graph.workers as worker (worker.name)}
				<line
					x1={HUB_X}
					y1="38"
					x2={worker.x}
					y2={worker.y - 13}
					class={stateStroke(worker.thread.state)}
					stroke-width="1.4"
					stroke-opacity="0.8"
				/>
			{/each}

			{#if graph.auditor}
				<line
					x1={HUB_X}
					y1="38"
					x2={HUB_X}
					y2={graph.auditorY - 13}
					class={stateStroke(graph.auditor.state)}
					stroke-width="1.4"
					stroke-dasharray="4 4"
					stroke-opacity="0.8"
				/>
			{/if}

			{#each graph.stageNodes as stage (stage.stage)}
				{#if stage.audit}
					<line
						x1={HUB_X}
						y1={graph.auditorY - 13}
						x2="92"
						y2={stage.y}
						class={stage.audit.ok ? 'stroke-[var(--fill-success)]' : 'stroke-[var(--fill-danger)]'}
						stroke-width="1.6"
						stroke-opacity="0.9"
					/>
					<text
						x={(HUB_X + 92) / 2}
						y={(graph.auditorY - 13 + stage.y) / 2}
						text-anchor="middle"
						class={stage.audit.ok ? 'fill-[var(--fill-success)]' : 'fill-[var(--fill-danger)]'}
						font-size="6.5"
						font-weight="700"
					>
						{stage.audit.ok ? 'PASS' : 'BLOCK'}
					</text>
				{/if}
			{/each}

			<g
				role="button"
				tabindex="0"
				aria-label="Open orchestrator"
				class="cursor-pointer"
				onclick={() => swarmStore.openMember('orchestrator')}
				onkeydown={(event) => activate(event, () => swarmStore.openMember('orchestrator'))}
			>
				<rect x="150" y="10" width="120" height="28" rx="14" class="fill-card stroke-primary" stroke-width="1.6" />
				<text x={HUB_X} y="28" text-anchor="middle" class="fill-foreground" font-size="9" font-weight="700">
					orchestrator
				</text>
			</g>

			{#each graph.stageNodes as stage (stage.stage)}
				<g
					role="button"
					tabindex="0"
					aria-label={`Open ${stage.stage} stage`}
					class="cursor-pointer"
					onclick={() => swarmStore.openStage(stage.stage)}
					onkeydown={(event) => activate(event, () => swarmStore.openStage(stage.stage))}
				>
					<text x="18" y={stage.y + 3} class="fill-foreground" font-size="8.5" font-weight="700">
						{STAGE_LABELS[stage.stage] ?? stage.stage}
					</text>
				</g>
			{/each}

			{#each graph.workers as worker (worker.name)}
				<g
					role="button"
					tabindex="0"
					aria-label={`Open ${worker.name}`}
					class="cursor-pointer"
					onclick={() => swarmStore.openMember(worker.name)}
					onkeydown={(event) => activate(event, () => swarmStore.openMember(worker.name))}
				>
					<circle
						cx={worker.x}
						cy={worker.y - 5}
						r="8"
						class={stateFill(worker.thread.state) + ' stroke-card'}
						stroke-width="1.6"
					/>
					<text
						x={worker.x}
						y={worker.y + 11}
						text-anchor="middle"
						class="fill-muted-foreground"
						font-size="6.5"
					>
						{shortName(worker.name)}
					</text>
				</g>
			{/each}

			{#if graph.auditor}
				<g
					role="button"
					tabindex="0"
					aria-label="Open auditor"
					class="cursor-pointer"
					onclick={() => swarmStore.openMember('auditor')}
					onkeydown={(event) => activate(event, () => swarmStore.openMember('auditor'))}
				>
					<circle
						cx={HUB_X}
						cy={graph.auditorY - 5}
						r="9"
						class={stateFill(graph.auditor.state) + ' stroke-card'}
						stroke-width="1.6"
					/>
					<text x={HUB_X} y={graph.auditorY + 14} text-anchor="middle" class="fill-foreground" font-size="7" font-weight="700">
						auditor
					</text>
				</g>
			{/if}
		</svg>
	</div>

	<div class="flex flex-col gap-2 rounded-md border border-border bg-card p-2.5">
		<div class="flex items-center gap-2">
			<span class="text-caption font-semibold text-foreground">Timeline</span>
			{#if swarmStore.isReplaying}
				<Badge variant="warning">REPLAY</Badge>
			{:else}
				<Badge variant="success">LIVE</Badge>
			{/if}
			<span class="ml-auto font-mono text-caption tabular-nums text-muted-foreground">
				seq {scrubValue}/{maxSeq}
			</span>
		</div>

		<input
			type="range"
			class="w-full accent-primary disabled:opacity-50"
			min="1"
			max={maxSeq}
			value={scrubValue}
			aria-label="Timeline scrubber"
			disabled={!canScrub}
			oninput={(event) => scrubTo(Number(event.currentTarget.value))}
		/>

		<div class="flex flex-wrap items-center gap-1">
			<Button variant="outline" size="xs" disabled={!canScrub} onclick={() => step(-1)}>
				<SkipBack class="size-3" />
				Step -1
			</Button>
			<Button variant="outline" size="xs" disabled={!canScrub} onclick={togglePlay}>
				{#if playing}
					<Pause class="size-3" />
					Pause
				{:else}
					<Play class="size-3" />
					Play
				{/if}
			</Button>
			<Button variant="outline" size="xs" disabled={!canScrub} onclick={() => step(1)}>
				Step +1
				<SkipForward class="size-3" />
			</Button>
			<Button variant="ghost" size="xs" class="ml-auto" onclick={live}>
				<Radio class="size-3" />
				Live
			</Button>
		</div>
	</div>
</div>
