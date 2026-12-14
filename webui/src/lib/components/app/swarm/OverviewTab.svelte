<script lang="ts">
	import { Badge, type BadgeVariant } from '@ggml-org/llama-ui/ui/badge';
	import { Button } from '@ggml-org/llama-ui/ui/button';
	import * as Card from '@ggml-org/llama-ui/ui/card';
	import * as Collapsible from '@ggml-org/llama-ui/ui/collapsible';
	import { Separator } from '@ggml-org/llama-ui/ui/separator';
	import { Switch } from '@ggml-org/llama-ui/ui/switch';
	import {
		AlertTriangle,
		CheckCircle2,
		ChevronDown,
		ChevronRight,
		Circle,
		CircleDashed,
		Download,
		FileDiff,
		GitBranch,
		Loader2,
		RotateCcw,
		Square,
		XCircle
	} from '@lucide/svelte';
	import MarkdownContent from '#lib/components/app/content/MarkdownContent/MarkdownContent.svelte';
	import { swarmStore, type SwarmStageAudit, type SwarmTask } from '#lib/stores/swarm.svelte.ts';
	import { openBoardArtifact } from './BoardTab.svelte';

	type Verdict = 'PASS' | 'WARN' | 'BLOCK' | 'pending';

	const STAGES: ReadonlyArray<string> = ['planning', 'prd', 'spec', 'implementation', 'qa'];

	let goalOpen = $state(true);
	let openStage = $state<string | null>(null);

	const goal = $derived(swarmStore.projection.goal || '');
	const tokens = $derived(swarmStore.projection.tokens);

	const elapsedMs = $derived.by((): number | null => {
		const start = swarmStore.projection.startedAtTs;
		const end = swarmStore.projection.lastTs;
		if (!start || !end) return null;

		return Math.max(0, (end - start) * 1000);
	});

	const groupedTasks = $derived.by((): Array<{ stage: string; tasks: SwarmTask[] }> => {
		const groups = new Map<string, SwarmTask[]>();
		for (const task of swarmStore.projection.tasks) {
			const key = task.stage || 'unassigned';
			const list = groups.get(key);
			if (list) list.push(task);
			else groups.set(key, [task]);
		}
		return [...groups.entries()]
			.sort((a, b) => STAGES.indexOf(a[0]) - STAGES.indexOf(b[0]) || a[0].localeCompare(b[0]))
			.map(([stage, tasks]) => ({ stage, tasks }));
	});

	const snapshots = $derived(swarmStore.snapshots);

	function formatDuration(ms: number | null): string {
		if (ms === null) return '—';
		if (ms < 1000) return `${Math.round(ms)}ms`;
		const totalSeconds = Math.round(ms / 1000);
		const hours = Math.floor(totalSeconds / 3600);
		const minutes = Math.floor((totalSeconds % 3600) / 60);
		const seconds = totalSeconds % 60;
		if (hours) return `${hours}h ${minutes}m`;
		if (minutes) return `${minutes}m ${seconds}s`;
		return `${seconds}s`;
	}

	function formatNumber(value: number): string {
		return Number.isFinite(value) ? value.toLocaleString() : '0';
	}

	function auditOf(stage: string): SwarmStageAudit | undefined {
		return swarmStore.mergedStageAudits[stage];
	}

	function detVerdict(audit: SwarmStageAudit | undefined): Verdict {
		if (!audit) return 'pending';
		if (!audit.deterministic_ok || audit.violations.length > 0) return 'BLOCK';
		if (audit.warnings.length > 0) return 'WARN';
		return 'PASS';
	}

	function llmVerdict(audit: SwarmStageAudit | undefined): Verdict {
		if (!audit) return 'pending';

		if (!audit.deterministic_ok && !audit.llm_notes) return 'pending';
		if (!audit.ok) return 'BLOCK';
		if (audit.warnings.length > 0) return 'WARN';
		return 'PASS';
	}

	function verdictVariant(verdict: Verdict): BadgeVariant {
		if (verdict === 'PASS') return 'success';
		if (verdict === 'WARN') return 'warning';
		if (verdict === 'BLOCK') return 'destructive';
		return 'secondary';
	}

	function toggleStage(stage: string): void {
		openStage = openStage === stage ? null : stage;
	}

	$effect(() => {
		const stage = swarmStore.selectedStage;
		if (stage) openStage = stage;
	});

	function statusLabel(status: SwarmTask['status']): string {
		return status.replace('_', ' ');
	}

	function statusVariant(status: SwarmTask['status']): BadgeVariant {
		if (status === 'done') return 'success';
		if (status === 'in_progress') return 'info';
		if (status === 'blocked' || status === 'failed') return 'destructive';
		if (status === 'stale') return 'warning';
		return 'secondary';
	}
</script>

<div class="flex flex-col gap-3 p-3">

	<Card.Root class="gap-3 py-3">
		<Card.Header class="px-3">
			<div class="flex w-full items-center justify-between gap-2">
				<Card.Title class="text-body-sm">Run goal</Card.Title>
				<Badge variant={swarmStore.isArchived ? 'secondary' : 'success'}>
					{swarmStore.isArchived ? 'ARCHIVED' : 'LIVE'}
				</Badge>
			</div>
		</Card.Header>
		<Card.Content class="px-3">
			<Collapsible.Root bind:open={goalOpen}>
				<Collapsible.Trigger
					class="flex w-full items-start gap-2 rounded-md px-1 py-1 text-left hover:bg-muted/50"
				>
					{#if goalOpen}
						<ChevronDown class="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
					{:else}
						<ChevronRight class="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
					{/if}
					{#if goalOpen}
						<span class="min-w-0 flex-1 text-body-sm text-foreground">Verbatim goal</span>
					{:else}
						<span class="min-w-0 flex-1 truncate text-body-sm text-foreground">
							{goal || 'No goal recorded yet'}
						</span>
					{/if}
				</Collapsible.Trigger>
				<Collapsible.Content>
					{#if goal}
						<div class="mt-1 max-h-56 overflow-y-auto rounded-md border border-border bg-muted/40 p-2">
							<MarkdownContent content={goal} />
						</div>
					{/if}
				</Collapsible.Content>
			</Collapsible.Root>

			<Separator class="my-2" />

			<dl class="grid grid-cols-2 gap-x-3 gap-y-1.5 text-caption">
				<div class="flex items-center justify-between gap-2">
					<dt class="text-muted-foreground">Elapsed</dt>
					<dd class="font-mono tabular-nums text-foreground">{formatDuration(elapsedMs)}</dd>
				</div>
				<div class="flex items-center justify-between gap-2">
					<dt class="text-muted-foreground">Tokens in</dt>
					<dd class="font-mono tabular-nums text-foreground">{formatNumber(tokens.input)}</dd>
				</div>
				<div class="flex items-center justify-between gap-2">
					<dt class="text-muted-foreground">Tokens out</dt>
					<dd class="font-mono tabular-nums text-foreground">{formatNumber(tokens.output)}</dd>
				</div>
				<div class="flex items-center justify-between gap-2">
					<dt class="text-muted-foreground">Tokens total</dt>
					<dd class="font-mono tabular-nums text-foreground">{formatNumber(tokens.total)}</dd>
				</div>
				<div class="flex items-center justify-between gap-2">
					<dt class="text-muted-foreground">Steers</dt>
					<dd class="font-mono tabular-nums text-foreground">{formatNumber(swarmStore.projection.steers)}</dd>
				</div>
				<div class="flex items-center justify-between gap-2">
					<dt class="text-muted-foreground">Reruns</dt>
					<dd class="font-mono tabular-nums text-foreground">{formatNumber(swarmStore.projection.reruns)}</dd>
				</div>
			</dl>

			<Separator class="my-2" />

			<div class="flex flex-wrap items-center gap-2">
				<label class="flex items-center gap-2 text-caption text-muted-foreground">
					<Switch
						checked={swarmStore.autoRerun}
						disabled={swarmStore.isArchived}
						onCheckedChange={(checked) => swarmStore.toggleAutoRerun(Boolean(checked))}
					/>
					auto_rerun
				</label>
				<div class="ml-auto flex items-center gap-2">
					{#if swarmStore.isBusy}
						<Button variant="danger-ghost" size="xs" onclick={() => swarmStore.abort()}>
							<Square class="size-3" />
							Abort
						</Button>
					{/if}
					<Button
						variant="outline"
						size="xs"
						disabled={!swarmStore.runId || swarmStore.actionBusy}
						onclick={() => swarmStore.runFriction()}
					>
						<AlertTriangle class="size-3" />
						{swarmStore.actionBusy ? 'Running…' : 'Run Friction Audit'}
					</Button>
				</div>
			</div>
		</Card.Content>
	</Card.Root>

	{#if swarmStore.frictionResult}
		{@const fr = swarmStore.frictionResult}
		<Card.Root class="gap-2 py-3">
			<Card.Header class="px-3">
				<div class="flex items-center justify-between gap-2">
					<Card.Title class="text-body-sm">Friction Audit</Card.Title>
					{#if fr.slowest_phase}
						<Badge variant="outline">slowest: {fr.slowest_phase}</Badge>
					{/if}
				</div>
			</Card.Header>
			<Card.Content class="flex flex-col gap-2 px-3 text-caption">
				{#if Array.isArray(fr.friction) && fr.friction.length > 0}
					<div>
						<p class="font-medium text-foreground">Friction points</p>
						<ul class="mt-1 list-disc pl-4 text-muted-foreground">
							{#each fr.friction as item}
								<li>{item}</li>
							{/each}
						</ul>
					</div>
				{/if}
				{#if Array.isArray(fr.worked) && fr.worked.length > 0}
					<div>
						<p class="font-medium text-foreground">What worked</p>
						<ul class="mt-1 list-disc pl-4 text-muted-foreground">
							{#each fr.worked as item}
								<li>{item}</li>
							{/each}
						</ul>
					</div>
				{/if}
				{#if fr.conclusion || fr.summary}
					<p class="whitespace-pre-wrap text-muted-foreground">{fr.conclusion || fr.summary}</p>
				{:else if !(Array.isArray(fr.friction) && fr.friction.length) && !(Array.isArray(fr.worked) && fr.worked.length)}
					<p class="text-muted-foreground">No friction points detected.</p>
				{/if}
			</Card.Content>
		</Card.Root>
	{/if}

	<Card.Root class="gap-2 py-3">
		<Card.Header class="px-3">
			<Card.Title class="text-body-sm">Stage audits</Card.Title>
		</Card.Header>
		<Card.Content class="px-3">
			<ul class="flex flex-col gap-1">
				{#each STAGES as stage (stage)}
					{@const audit = auditOf(stage)}
					{@const phase = swarmStore.projection.phases[stage]}
					{@const det = detVerdict(audit)}
					{@const llm = llmVerdict(audit)}
					{@const expanded = openStage === stage}
					<li class="rounded-md border border-border">
						<button
							type="button"
							class="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-muted/50"
							aria-expanded={expanded}
							onclick={() => toggleStage(stage)}
						>
							{#if expanded}
								<ChevronDown class="size-3.5 shrink-0 text-muted-foreground" />
							{:else}
								<ChevronRight class="size-3.5 shrink-0 text-muted-foreground" />
							{/if}
							<span class="min-w-0 flex-1 truncate text-body-sm font-medium text-foreground">{stage}</span>
							{#if phase}
								<span class="shrink-0 text-caption text-muted-foreground">{phase.status}</span>
							{/if}
							<Badge variant={verdictVariant(det)}>det {det}</Badge>
							<Badge variant={verdictVariant(llm)}>llm {llm}</Badge>
						</button>

						{#if expanded}
							<div class="flex flex-col gap-2 border-t border-border px-2 py-2">
								{#if !audit}
									<p class="text-caption text-muted-foreground">No audit recorded for this stage yet.</p>
								{:else}
									{#if audit.violations.length > 0}
										<div>
											<p class="mb-1 text-caption font-semibold text-foreground">Violations</p>
											<ul class="list-disc pl-4 text-caption text-muted-foreground">
												{#each audit.violations as violation, index (index)}
													<li>{violation}</li>
												{/each}
											</ul>
										</div>
									{/if}
									{#if audit.warnings.length > 0}
										<div>
											<p class="mb-1 text-caption font-semibold text-foreground">Warnings</p>
											<ul class="list-disc pl-4 text-caption text-muted-foreground">
												{#each audit.warnings as warning, index (index)}
													<li>{warning}</li>
												{/each}
											</ul>
										</div>
									{/if}
									{#if audit.llm_notes}
										<div>
											<p class="mb-1 text-caption font-semibold text-foreground">Auditor notes</p>
											<div class="rounded-md bg-muted/40 p-2">
												<MarkdownContent content={audit.llm_notes} />
											</div>
										</div>
									{/if}
									{#if audit.fix_prompt}
										<div>
											<p class="mb-1 text-caption font-semibold text-foreground">fix_prompt</p>
											<div class="rounded-md border border-border bg-muted/40 p-2">
												<MarkdownContent content={audit.fix_prompt} />
											</div>
										</div>
									{/if}
									{#if audit.violations.length === 0 && audit.warnings.length === 0 && !audit.fix_prompt}
										<p class="text-caption text-muted-foreground">Clean audit.</p>
									{/if}
								{/if}
							</div>
						{/if}
					</li>
				{/each}
			</ul>
		</Card.Content>
	</Card.Root>

	<Card.Root class="gap-2 py-3">
		<Card.Header class="px-3">
			<Card.Title class="text-body-sm">Tasks</Card.Title>
		</Card.Header>
		<Card.Content class="px-3">
			{#if groupedTasks.length === 0}
				<p class="text-caption text-muted-foreground">No tasks yet.</p>
			{:else}
				<div class="flex flex-col gap-3">
					{#each groupedTasks as group (group.stage)}
						<div>
							<p class="mb-1 flex items-center gap-1.5 text-caption font-semibold text-muted-foreground">
								<GitBranch class="size-3" />
								{group.stage}
								<span class="font-normal">({group.tasks.length})</span>
							</p>
							<ul class="flex flex-col gap-1">
								{#each group.tasks as task (task.id)}
									<li class="flex flex-col gap-1 rounded-md border border-border px-2 py-1.5">
										<div class="flex items-center gap-1.5">
											{#if task.status === 'done'}
												<CheckCircle2 class="size-3.5 shrink-0 text-foreground" />
											{:else if task.status === 'in_progress'}
												<Loader2 class="size-3.5 shrink-0 animate-spin text-muted-foreground" />
											{:else if task.status === 'failed' || task.status === 'blocked'}
												<XCircle class="size-3.5 shrink-0 text-muted-foreground" />
											{:else if task.status === 'stale'}
												<AlertTriangle class="size-3.5 shrink-0 text-muted-foreground" />
											{:else if task.status === 'pending'}
												<CircleDashed class="size-3.5 shrink-0 text-muted-foreground" />
											{:else}
												<Circle class="size-3.5 shrink-0 text-muted-foreground" />
											{/if}
											<span class="shrink-0 font-mono text-caption text-muted-foreground">{task.id}</span>
											<span class="min-w-0 flex-1 truncate text-caption text-foreground" title={task.title}>
												{task.title || '(untitled)'}
											</span>
											<Badge variant={statusVariant(task.status)}>{statusLabel(task.status)}</Badge>
											<Badge variant="outline">attempt {task.attempt}</Badge>
										</div>
										<div class="flex flex-wrap items-center gap-1">
											{#if task.owner}
												<button
													type="button"
													class="rounded-md border border-border px-1.5 py-0.5 text-caption text-muted-foreground hover:bg-muted hover:text-foreground"
													onclick={() => swarmStore.openMember(task.owner)}
												>
													@{task.owner}
												</button>
											{/if}
											{#each task.depends_on as dependency (dependency)}
												<span
													class="rounded-md border border-border px-1.5 py-0.5 font-mono text-caption text-muted-foreground"
												>
													dep {dependency}
												</span>
											{/each}
											{#if task.artifact}
												<button
													type="button"
													class="rounded-md border border-border px-1.5 py-0.5 text-caption text-muted-foreground hover:bg-muted hover:text-foreground"
													onclick={() => {
														openBoardArtifact(task.artifact);
														swarmStore.openArtifact(task.artifact);
													}}
												>
													<FileDiff class="mr-1 inline size-3 align-[-2px]" />
													{task.artifact}
												</button>
											{/if}
										</div>
									</li>
								{/each}
							</ul>
						</div>
					{/each}
				</div>
			{/if}
		</Card.Content>
	</Card.Root>

	<Card.Root class="gap-2 py-3">
		<Card.Header class="px-3">
			<Card.Title class="text-body-sm">Snapshots &amp; recovery</Card.Title>
		</Card.Header>
		<Card.Content class="px-3">
			{#if snapshots.length === 0}
				<p class="text-caption text-muted-foreground">No snapshots recorded.</p>
			{:else}
				<ul class="flex flex-col gap-1">
					{#each snapshots as snapshot (snapshot.version)}
						<li class="flex flex-wrap items-center gap-1.5 rounded-md border border-border px-2 py-1.5">
							<span class="font-mono text-caption text-foreground">{snapshot.version}</span>
							<span class="min-w-0 flex-1 truncate text-caption text-muted-foreground" title={snapshot.reason}>
								{snapshot.reason || 'no reason'}
							</span>
							<Badge variant="outline">{snapshot.files.length} files</Badge>
							<Button
								variant="ghost"
								size="xs"
								disabled={swarmStore.actionBusy}
								onclick={() => swarmStore.loadDiff(snapshot.version)}
							>
								<FileDiff class="size-3" />
								Diff
							</Button>
							<Button
								variant="ghost"
								size="xs"
								disabled={swarmStore.isArchived || swarmStore.isReplaying || swarmStore.actionBusy}
								onclick={() => swarmStore.rollback(snapshot.version)}
							>
								<RotateCcw class="size-3" />
								Rollback
							</Button>
						</li>
					{/each}
				</ul>
			{/if}

			{#if swarmStore.selectedDiff}
				<div class="mt-2">
					<div class="mb-1 flex items-center justify-between gap-2">
						<p class="text-caption font-semibold text-foreground">
							diff · <span class="font-mono">{swarmStore.selectedDiff.version}</span>
						</p>
						<Button
							variant="ghost"
							size="xs"
							onclick={() => swarmStore.loadDiff(swarmStore.selectedDiff?.version)}
						>
							<Download class="size-3" />
							Reload
						</Button>
					</div>
					<pre
						class="max-h-72 overflow-auto rounded-md border border-border bg-muted p-2 font-mono text-caption text-foreground"><code>{swarmStore.selectedDiff.text}</code></pre>
				</div>
			{/if}
		</Card.Content>
	</Card.Root>
</div>
