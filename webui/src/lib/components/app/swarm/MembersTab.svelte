<script lang="ts">
	import { Badge } from '@ggml-org/llama-ui/ui/badge';
	import { Button } from '@ggml-org/llama-ui/ui/button';
	import { Input } from '@ggml-org/llama-ui/ui/input';
	import { Separator } from '@ggml-org/llama-ui/ui/separator';
	import { AlertTriangle, ArrowLeft, FileText, GitBranch, Send, Skull } from '@lucide/svelte';
	import MarkdownContent from '#lib/components/app/content/MarkdownContent/MarkdownContent.svelte';
	import { swarmStore, causalChain, type SwarmThread } from '#lib/stores/swarm.svelte.ts';

	const ROLE_ORDER: Record<string, number> = { orchestrator: 0, auditor: 1 };

	let message = $state('');
	let current = $state<string | null>(null);

	const roster = $derived.by((): SwarmThread[] => {
		return Object.values(swarmStore.mergedThreads).sort((a, b) => {
			const ao = ROLE_ORDER[a.name] ?? 2;
			const bo = ROLE_ORDER[b.name] ?? 2;
			if (ao !== bo) return ao - bo;
			return a.name.localeCompare(b.name);
		});
	});

	const selected = $derived(
		swarmStore.selectedMember
			? (swarmStore.mergedThreads[swarmStore.selectedMember] ?? null)
			: null
	);

	const transcript = $derived(
		selected ? (swarmStore.projection.threadTranscripts[selected.name] ?? []) : []
	);

	const chain = $derived.by(() => {
		if (!selected) return [];
		const failed = selected.state === 'failed' || selected.errors > 0;
		if (!failed) return [];
		const entries = swarmStore.projection.threadTranscripts[selected.name] ?? [];
		const errorEntry = [...entries].reverse().find((entry) => entry.kind === 'error' && entry.parent_id);
		if (!errorEntry?.parent_id) return [];
		return causalChain(swarmStore.projection.eventsById, errorEntry.parent_id);
	});

	const steerDisabled = $derived(
		!selected ||
			swarmStore.isArchived ||
			swarmStore.isReplaying ||
			swarmStore.actionBusy ||
			selected.name === 'auditor' ||
			selected.state === 'killed' ||
			selected.state === 'failed'
	);

	const killDisabled = $derived(
		!selected ||
			swarmStore.isArchived ||
			swarmStore.isReplaying ||
			swarmStore.actionBusy ||
			selected.name === 'orchestrator' ||
			selected.name === 'auditor' ||
			selected.state === 'killed'
	);

	$effect(() => {
		const name = swarmStore.selectedMember;
		if (name !== current) {
			current = name;
			message = '';
		}
	});

	function modelOf(thread: SwarmThread): string {
		return swarmStore.config?.tier_models?.[thread.tier] || swarmStore.model || '—';
	}

	function formatTokens(n?: number): string {
		if (!n || n <= 0) return '';
		if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M tok`;
		if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k tok`;
		return `${n} tok`;
	}

	function statusMeta(state: string, tokens?: number): { dot: string; label: string; strike: string } {
		const tok = formatTokens(tokens);
		const suffix = tok ? ` · ${tok}` : '';
		switch (state) {
			case 'running':
				return { dot: 'bg-primary animate-pulse', label: `running${suffix}`, strike: '' };
			case 'waiting':
				return { dot: 'bg-[var(--fill-warning)]', label: `idle${suffix}`, strike: '' };
			case 'done':
				return { dot: 'bg-[var(--fill-success)]', label: `done${suffix}`, strike: '' };
			case 'failed':
				return { dot: 'bg-[var(--fill-danger)]', label: `failed${suffix}`, strike: '' };
			default:
				return { dot: 'bg-muted-foreground', label: `killed${suffix}`, strike: 'line-through' };
		}
	}

	function back(): void {
		swarmStore.selectedMember = null;
	}

	async function sendSteer(): Promise<void> {
		if (!selected || steerDisabled) return;
		const text = message.trim();
		if (!text) return;
		await swarmStore.steerThread(selected.name, text);
		message = '';
	}
</script>

<div class="flex flex-col gap-2 p-3">
	{#if selected}

		<div class="flex items-center gap-2">
			<Button variant="ghost" size="xs" onclick={back}>
				<ArrowLeft class="size-3" />
				Back
			</Button>
			<span class="min-w-0 flex-1 truncate font-mono text-body-sm font-semibold text-foreground" title={selected.name}>
				{selected.name}
			</span>
			<Badge variant="outline">{selected.role || 'worker'}</Badge>
			{#if selected.tier}
				<Badge variant="secondary">{selected.tier}</Badge>
			{/if}
		</div>

		<div class="rounded-md border border-border bg-card p-2.5">
			<div class="flex flex-wrap items-center gap-1.5">
				<span class="text-caption text-muted-foreground">model</span>
				<span class="min-w-0 flex-1 truncate font-mono text-caption text-foreground" title={modelOf(selected)}>
					{modelOf(selected)}
				</span>
				<Badge variant={selected.errors ? 'destructive' : 'outline'}>{selected.errors} errors</Badge>
				<Badge variant="outline">{selected.turns} turns</Badge>
			</div>

			{#if selected.task_id}
				<div class="mt-1.5 flex items-center gap-1.5 text-caption text-muted-foreground">
					<GitBranch class="size-3" />
					task <span class="font-mono text-foreground">{selected.task_id}</span>
				</div>
			{/if}

			{#if selected.owned_files.length > 0}
				<div class="mt-1.5 flex flex-wrap items-center gap-1">
					{#each selected.owned_files as file (file)}
						<span class="max-w-full truncate rounded-md border border-border px-1.5 py-0.5 font-mono text-caption text-muted-foreground" title={file}>
							{file}
						</span>
					{/each}
				</div>
			{/if}

			{#if chain.length > 0}
				<div class="mt-2">
					<p class="mb-1 flex items-center gap-1 text-caption font-semibold text-foreground">
						<AlertTriangle class="size-3" />
						Causal chain
					</p>
					<ol class="flex flex-wrap items-center gap-1 text-caption text-muted-foreground">
						{#each chain as link, index (link.id)}
							<li class="flex items-center gap-1">
								{#if index > 0}
									<span class="text-muted-foreground">→</span>
								{/if}
								<span class="rounded-md border border-border px-1.5 py-0.5 font-mono">
									#{link.seq} {link.kind} · {link.agent || link.phase}
								</span>
							</li>
						{/each}
					</ol>
				</div>
			{/if}
		</div>

		<Separator />

		<div class="flex flex-col gap-1.5">
			<p class="text-caption font-semibold text-foreground">Transcript</p>
			{#if transcript.length === 0}
				<p class="rounded-md border border-border bg-muted/40 p-2 text-caption text-muted-foreground">
					No transcript entries recorded for this thread yet.
				</p>
			{:else}
				{#each transcript as entry (entry.id)}
					{#if entry.kind === 'text'}
						<div class="rounded-md border border-border bg-card p-2">
							<MarkdownContent content={entry.text} />
						</div>
					{:else if entry.kind === 'error'}
						<details class="rounded-md border border-[var(--line-danger-soft)] bg-[var(--surface-danger)]" open>
							<summary class="flex cursor-pointer items-center gap-1 px-2 py-1 text-caption font-semibold text-[var(--fg-danger)]">
								<AlertTriangle class="size-3" />
								error · {entry.title}
							</summary>
							<pre class="max-h-64 overflow-auto border-t border-border p-2 font-mono text-caption whitespace-pre-wrap text-foreground">{entry.text}</pre>
						</details>
					{:else}
						<details class="rounded-md border border-border bg-muted/40">
							<summary class="flex cursor-pointer items-center gap-1 px-2 py-1 text-caption font-medium text-foreground">
								{#if entry.kind === 'prompt'}
									<FileText class="size-3 text-muted-foreground" />
								{:else}
									<GitBranch class="size-3 text-muted-foreground" />
								{/if}
								{entry.kind} · {entry.title}
								{#if entry.delivered}
									<span class="text-muted-foreground">({entry.delivered})</span>
								{/if}
								<span class="ml-auto font-mono text-muted-foreground">#{entry.seq}</span>
							</summary>
							<pre class="max-h-64 overflow-auto border-t border-border p-2 font-mono text-caption whitespace-pre-wrap text-foreground">{entry.text}</pre>
						</details>
					{/if}
				{/each}
			{/if}
		</div>

		<Separator />

		<div class="flex flex-col gap-1.5">
			<label class="text-caption font-semibold text-foreground" for="member-steer">
				Steer / Message {selected.name}
			</label>
			<div class="flex items-center gap-1.5">
				<Input
					id="member-steer"
					bind:value={message}
					placeholder={steerDisabled ? 'Steering unavailable' : `Message ${selected.name}…`}
					disabled={steerDisabled}
					onkeydown={(event) => {
						if (event.key === 'Enter' && !event.shiftKey) {
							event.preventDefault();
							void sendSteer();
						}
					}}
				/>
				<Button size="sm" disabled={steerDisabled || !message.trim()} onclick={() => void sendSteer()}>
					<Send class="size-3.5" />
					Send
				</Button>
			</div>
			<div class="flex items-center gap-1.5">
				<Button
					variant="danger-ghost"
					size="xs"
					disabled={killDisabled}
					onclick={() => swarmStore.killThread(selected.name)}
				>
					<Skull class="size-3" />
					Kill
				</Button>
				{#if swarmStore.isArchived}
					<span class="text-caption text-muted-foreground">Archived run is read-only.</span>
				{:else if swarmStore.isReplaying}
					<span class="text-caption text-muted-foreground">Jump to Live to steer or kill.</span>
				{/if}
			</div>
		</div>
	{:else}

		{#if roster.length === 0}
			<p class="py-6 text-center text-caption text-muted-foreground">No members in this run yet.</p>
		{:else}
			<ul class="flex flex-col gap-1.5">
				{#each roster as thread (thread.name)}
					{@const meta = statusMeta(thread.state, thread.tokens)}
					<li>
						<button
							type="button"
							class="w-full rounded-md border border-border bg-card px-2 py-1.5 text-left transition-colors hover:bg-muted/50"
							onclick={() => swarmStore.openMember(thread.name)}
						>
							<div class="flex flex-wrap items-center gap-1.5">
								<span class="size-2 shrink-0 rounded-full {meta.dot}"></span>
								<span class="min-w-0 flex-1 truncate font-mono text-body-sm font-medium text-foreground {meta.strike}" title={thread.name}>
									{thread.name}
								</span>
								<Badge variant="outline">{thread.role || 'worker'}</Badge>
								{#if thread.tier}
									<Badge variant="secondary">{thread.tier}</Badge>
								{/if}
								<Badge variant={thread.errors ? 'destructive' : 'outline'}>{thread.errors} err</Badge>
								<Badge variant="outline">{thread.turns} turns</Badge>
							</div>
							<div class="mt-1 flex flex-wrap items-center gap-1.5 text-caption text-muted-foreground">
								<span class="inline-flex items-center gap-1">
									<span class="size-1.5 rounded-full {meta.dot}"></span>
									{meta.label}
								</span>
								<span class="truncate font-mono" title={modelOf(thread)}>{modelOf(thread)}</span>
							</div>
							{#if thread.owned_files.length > 0}
								<div class="mt-1 flex flex-wrap gap-1">
									{#each thread.owned_files as file (file)}
										<span class="max-w-full truncate rounded-md border border-border px-1.5 py-0.5 font-mono text-caption text-muted-foreground" title={file}>
											{file}
										</span>
									{/each}
								</div>
							{/if}
						</button>
					</li>
				{/each}
			</ul>
		{/if}
	{/if}
</div>
