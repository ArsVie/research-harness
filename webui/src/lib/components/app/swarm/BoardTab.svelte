<script module lang="ts">
	import { swarmStore } from '#lib/stores/swarm.svelte.ts';

	export type BoardMode = 'feed' | 'files';

	export type BoardFilesSection = 'board' | 'artifacts' | 'files';

	const STAGE_ARTIFACTS: Record<string, string> = {
		planning: 'plan.md',
		prd: 'prd.md',
		spec: 'spec.md',
		prd_spec: 'prd_spec.md',
		implementation: 'implementation.md',
		qa: 'qa.md'
	};

	function baseName(path: string): string {
		const clean = path.replace(/\\/g, '/');
		return clean.slice(clean.lastIndexOf('/') + 1);
	}

	export function resolveArtifactName(name: string, keys: string[]): string | null {
		const wanted = baseName(name).toLowerCase();
		if (!wanted) return null;
		const candidates = new Set<string>([wanted, `${wanted}.md`]);
		const alias = STAGE_ARTIFACTS[wanted];
		if (alias) candidates.add(alias.toLowerCase());
		for (const key of keys) {
			if (candidates.has(key.toLowerCase()) || candidates.has(baseName(key).toLowerCase())) {
				return key;
			}
		}
		return null;
	}

	export function openBoardArtifact(name: string): void {
		swarmStore.boardMode = 'files';
		swarmStore.boardFilesSection = 'artifacts';
		swarmStore.selectedArtifact = name || null;
	}
</script>

<script lang="ts">
	import { Badge } from '@ggml-org/llama-ui/ui/badge';
	import { Button } from '@ggml-org/llama-ui/ui/button';
	import { Separator } from '@ggml-org/llama-ui/ui/separator';
	import {
		AlertTriangle,
		Check,
		ClipboardList,
		Copy,
		Download,
		ExternalLink,
		FileCode2,
		FileText,
		FlaskConical,
		FolderOpen
	} from '@lucide/svelte';
	import MarkdownContent from '#lib/components/app/content/MarkdownContent/MarkdownContent.svelte';

	type FeedFilter = 'all' | 'board' | 'audits' | 'spikes' | 'errors';

	const FEED_FILTERS: ReadonlyArray<{ id: FeedFilter; label: string }> = [
		{ id: 'all', label: 'all' },
		{ id: 'board', label: 'board' },
		{ id: 'audits', label: 'audits' },
		{ id: 'spikes', label: 'spikes' },
		{ id: 'errors', label: 'errors' }
	];

	const FILES_MODES: ReadonlyArray<{ id: BoardFilesSection; label: string }> = [
		{ id: 'board', label: 'Shared Board' },
		{ id: 'artifacts', label: 'Stage Artifacts' },
		{ id: 'files', label: 'Workdir Files' }
	];

	const MAX_OUTPUT = 240;

	let filter = $state<FeedFilter>('all');
	let selectedBoard = $state<string | null>(null);
	let selectedFile = $state<string | null>(null);
	let copyNote = $state<string | null>(null);

	const feed = $derived.by(() => {
		const items = [...swarmStore.projection.boardFeed].sort((a, b) => a.seq - b.seq);
		if (filter === 'all') return items;
		return items.filter((item) => item.category === filter);
	});

	const artifactNames = $derived(Object.keys(swarmStore.artifactsCache));

	const activeArtifact = $derived.by((): string | null => {
		const requested = swarmStore.selectedArtifact;
		if (!requested) return artifactNames[0] ?? null;

		return resolveArtifactName(requested, artifactNames) ?? requested;
	});

	const artifactText = $derived(activeArtifact ? (swarmStore.artifactsCache[activeArtifact] ?? '') : '');

	const activeFile = $derived(
		selectedFile && selectedFile in swarmStore.filesCache ? selectedFile : null
	);

	const fileText = $derived(activeFile ? (swarmStore.filesCache[activeFile] ?? '') : '');

	const boardText = $derived(selectedBoard ? (swarmStore.boardCache[selectedBoard] ?? null) : null);

	function truncate(text: string, limit = MAX_OUTPUT): string {
		const clean = text ?? '';
		return clean.length > limit ? `${clean.slice(0, limit)}…` : clean;
	}

	function configText(config: Record<string, unknown>): string {
		try {
			return JSON.stringify(config ?? {});
		} catch {
			return '';
		}
	}

	function selectFileMode(next: BoardFilesSection): void {
		swarmStore.boardFilesSection = next;
		if (next === 'board') void swarmStore.refreshState();
		if (next === 'files' || next === 'artifacts') void swarmStore.refreshArtifacts();
	}

	function openBoardSection(stage: string, section: string): void {
		selectedBoard = `${stage}/${section}`;
		void swarmStore.loadBoardSection(stage, section);
	}

	function openWorkdirFile(path: string): void {
		selectedFile = path;
		void swarmStore.loadWorkdirFile(path);
	}

	async function copyText(text: string): Promise<void> {
		try {
			await navigator.clipboard.writeText(text);
			copyNote = 'Copied';
		} catch {
			copyNote = 'Copy failed';
		}
		setTimeout(() => (copyNote = null), 1500);
	}

	function downloadText(name: string, text: string): void {
		const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
		const url = URL.createObjectURL(blob);
		const anchor = document.createElement('a');
		anchor.href = url;
		anchor.download = name || 'file.txt';
		anchor.click();
		URL.revokeObjectURL(url);
	}
</script>

<div class="flex flex-col gap-2 p-3">

	<div class="inline-flex w-fit items-center gap-0.5 rounded-lg border border-border bg-muted p-0.5">
		<button
			type="button"
			class="rounded-md px-2.5 py-1 text-caption {swarmStore.boardMode === 'feed'
				? 'bg-card text-foreground shadow-sm'
				: 'text-muted-foreground hover:text-foreground'}"
			aria-pressed={swarmStore.boardMode === 'feed'}
			onclick={() => (swarmStore.boardMode = 'feed')}
		>
			Feed
		</button>
		<button
			type="button"
			class="rounded-md px-2.5 py-1 text-caption {swarmStore.boardMode === 'files'
				? 'bg-card text-foreground shadow-sm'
				: 'text-muted-foreground hover:text-foreground'}"
			aria-pressed={swarmStore.boardMode === 'files'}
			onclick={() => {
				swarmStore.boardMode = 'files';
				void swarmStore.refreshArtifacts();
			}}
		>
			Files &amp; Artifacts
		</button>
	</div>

	{#if swarmStore.boardMode === 'feed'}

		<div class="flex flex-wrap items-center gap-1">
			{#each FEED_FILTERS as chip (chip.id)}
				<button
					type="button"
					class="rounded-full border border-border px-2 py-0.5 text-caption {filter === chip.id
						? 'bg-foreground text-background'
						: 'text-muted-foreground hover:bg-muted hover:text-foreground'}"
					aria-pressed={filter === chip.id}
					onclick={() => (filter = chip.id)}
				>
					{chip.label}
				</button>
			{/each}
			<span class="ml-auto text-caption text-muted-foreground">{feed.length} items</span>
		</div>

		{#if feed.length === 0}
			<p class="py-6 text-center text-caption text-muted-foreground">Nothing in the feed yet.</p>
		{:else}
			<ul class="flex flex-col gap-1.5">
				{#each feed as item (item.id)}
					<li class="rounded-md border border-border bg-card px-2 py-1.5">
						<div class="flex flex-wrap items-center gap-1.5">
							{#if item.category === 'spikes'}
								<FlaskConical class="size-3.5 shrink-0 text-muted-foreground" />
							{:else if item.category === 'errors'}
								<AlertTriangle class="size-3.5 shrink-0 text-muted-foreground" />
							{:else if item.category === 'board'}
								<ClipboardList class="size-3.5 shrink-0 text-muted-foreground" />
							{:else}
								<FileText class="size-3.5 shrink-0 text-muted-foreground" />
							{/if}
							<span class="min-w-0 flex-1 truncate text-caption font-medium text-foreground" title={item.title}>
								{item.title}
							</span>
							{#if item.badge}
								<Badge variant={item.ok === false ? 'destructive' : 'outline'}>{item.badge}</Badge>
							{/if}
							<span class="shrink-0 font-mono text-caption text-muted-foreground">#{item.seq}</span>
						</div>

						{#if item.summary}
							<p class="mt-1 line-clamp-2 text-caption text-muted-foreground" title={item.summary}>
								{item.summary}
							</p>
						{/if}

						{#if item.spike}
							{@const spike = item.spike}
							<div class="mt-1.5 flex flex-col gap-1.5 rounded-md border border-border bg-muted/40 p-2">
								<div>
									<p class="text-caption font-semibold text-foreground">Hypothesis</p>
									<p class="text-caption text-muted-foreground">{spike.hypothesis || '(none)'}</p>
								</div>
								{#if spike.outcomes.length > 0}
									<div class="overflow-x-auto">
										<table class="w-full border-collapse text-left text-caption">
											<thead>
												<tr class="text-muted-foreground">
													<th class="pr-2 pb-1 font-medium">config</th>
													<th class="pr-2 pb-1 font-medium">repro_key</th>
													<th class="pr-2 pb-1 font-medium">exit</th>
													<th class="pr-2 pb-1 font-medium">ms</th>
													<th class="pr-2 pb-1 font-medium">stdout</th>
													<th class="pb-1 font-medium">stderr</th>
												</tr>
											</thead>
											<tbody>
												{#each spike.outcomes as outcome, index (outcome.spike_id + '-' + index)}
													<tr class="border-t border-border align-top">
														<td class="max-w-40 pr-2 py-1 font-mono text-foreground">
															<span class="block truncate" title={configText(outcome.config)}>
																{configText(outcome.config)}
															</span>
														</td>
														<td class="pr-2 py-1 font-mono text-muted-foreground">
															{#if outcome.repro_key}
																<span class="inline-flex items-center gap-1">
																	<span class="max-w-28 truncate" title={outcome.repro_key}>{outcome.repro_key}</span>
																	{#if outcome.cached}
																		<Badge variant="info">cached</Badge>
																	{/if}
																</span>
															{:else}
																<span>—</span>
															{/if}
														</td>
														<td class="pr-2 py-1 font-mono tabular-nums text-foreground">{outcome.exit_code}</td>
														<td class="pr-2 py-1 font-mono tabular-nums text-muted-foreground">
															{outcome.elapsed_ms}
														</td>
														<td class="max-w-48 pr-2 py-1 font-mono text-muted-foreground">
															<span class="block truncate" title={outcome.stdout}>{truncate(outcome.stdout)}</span>
														</td>
														<td class="max-w-48 py-1 font-mono text-muted-foreground">
															<span class="block truncate" title={outcome.stderr}>{truncate(outcome.stderr)}</span>
														</td>
													</tr>
												{/each}
											</tbody>
										</table>
									</div>
								{/if}
								{#if spike.summary}
									<div class="rounded-md bg-background p-1.5">
										<MarkdownContent content={spike.summary} />
									</div>
								{/if}
							</div>
						{/if}
					</li>
				{/each}
			</ul>
		{/if}
	{:else}

		<div class="flex flex-wrap items-center gap-1">
			{#each FILES_MODES as entry (entry.id)}
				<button
					type="button"
					class="rounded-full border border-border px-2 py-0.5 text-caption {swarmStore.boardFilesSection === entry.id
						? 'bg-foreground text-background'
						: 'text-muted-foreground hover:bg-muted hover:text-foreground'}"
					aria-pressed={swarmStore.boardFilesSection === entry.id}
					onclick={() => selectFileMode(entry.id)}
				>
					{entry.label}
				</button>
			{/each}
		</div>

		<Separator />

		{#if swarmStore.boardFilesSection === 'board'}
			{#if swarmStore.boardSections.length === 0}
				<p class="py-6 text-center text-caption text-muted-foreground">No board sections written yet.</p>
			{:else}
				<ul class="flex flex-col gap-0.5">
					{#each swarmStore.boardSections as section (`${section.stage}/${section.section}`)}
						{@const key = `${section.stage}/${section.section}`}
						<li>
							<button
								type="button"
								class="flex w-full items-center gap-1.5 rounded-md px-2 py-1 text-left text-caption hover:bg-muted {selectedBoard === key
									? 'bg-muted text-foreground'
									: 'text-muted-foreground'}"
								onclick={() => openBoardSection(section.stage, section.section)}
							>
								<FileText class="size-3.5 shrink-0" />
								<span class="min-w-0 flex-1 truncate font-mono">{section.stage}/{section.section}</span>
								<span class="shrink-0 tabular-nums">{section.chars} B</span>
							</button>
						</li>
					{/each}
				</ul>

				{#if boardText !== null}
					<div class="rounded-md border border-border bg-card p-2">
						<MarkdownContent content={boardText} />
					</div>
				{:else if selectedBoard}
					<p class="text-caption text-muted-foreground">Loading {selectedBoard}…</p>
				{:else}
					<p class="text-caption text-muted-foreground">Pick a board section to read it.</p>
				{/if}
			{/if}
		{:else if swarmStore.boardFilesSection === 'artifacts'}
			{#if artifactNames.length === 0}
				<p class="py-6 text-center text-caption text-muted-foreground">No stage artifacts saved yet.</p>
			{:else}
				<ul class="flex flex-col gap-0.5">
					{#each artifactNames as name (name)}
						<li>
							<button
								type="button"
								class="flex w-full items-center gap-1.5 rounded-md px-2 py-1 text-left text-caption hover:bg-muted {activeArtifact === name
									? 'bg-muted text-foreground'
									: 'text-muted-foreground'}"
								onclick={() => (swarmStore.selectedArtifact = name)}
							>
								<FileCode2 class="size-3.5 shrink-0" />
								<span class="min-w-0 flex-1 truncate font-mono">{name}</span>
							</button>
						</li>
					{/each}
				</ul>

				{#if activeArtifact}
					<div class="rounded-md border border-border bg-card p-2">
						<p class="mb-1 text-caption text-muted-foreground">
							Rendered verbatim from the run's saved artifact
							<span class="font-mono">{activeArtifact}</span>.
						</p>
						<MarkdownContent content={artifactText} />
					</div>
				{/if}
			{/if}
		{:else}
			{#if swarmStore.workdirFiles.length === 0}
				<p class="py-6 text-center text-caption text-muted-foreground">No workdir files listed.</p>
			{:else}
				<ul class="flex flex-col gap-0.5">
					{#each swarmStore.workdirFiles as path (path)}
						<li>
							<button
								type="button"
								class="flex w-full items-center gap-1.5 rounded-md px-2 py-1 text-left text-caption hover:bg-muted {activeFile === path
									? 'bg-muted text-foreground'
									: 'text-muted-foreground'}"
								title={path}
								onclick={() => openWorkdirFile(path)}
							>
								<FolderOpen class="size-3.5 shrink-0" />
								<span class="min-w-0 flex-1 truncate font-mono">{path}</span>
							</button>
						</li>
					{/each}
				</ul>

				{#if activeFile}
					<div class="flex flex-col gap-1">
						<div class="flex items-center gap-1.5">
							<span class="min-w-0 flex-1 truncate font-mono text-caption text-muted-foreground">{activeFile}</span>
							{#if copyNote}
								<span class="text-caption text-muted-foreground">{copyNote}</span>
							{/if}
							<Button
								variant="ghost"
								size="xs"
								title="Open file in a new browser tab"
								onclick={() => window.open(swarmStore.rawFileUrl(activeFile), '_blank', 'noopener')}
							>
								<ExternalLink class="size-3" />
								Open
							</Button>
							<Button
								variant="ghost"
								size="xs"
								title="Reveal file in Explorer"
								onclick={() => void swarmStore.revealWorkdirFile(activeFile)}
							>
								<FolderOpen class="size-3" />
								Explorer
							</Button>
							<Button variant="ghost" size="xs" onclick={() => void copyText(fileText)}>
								{#if copyNote === 'Copied'}
									<Check class="size-3" />
								{:else}
									<Copy class="size-3" />
								{/if}
								Copy
							</Button>
							<Button
								variant="ghost"
								size="xs"
								onclick={() => downloadText(baseName(activeFile), fileText)}
							>
								<Download class="size-3" />
								Download
							</Button>
						</div>
						<pre
							class="max-h-96 overflow-auto rounded-md border border-border bg-muted p-2 font-mono text-caption text-foreground"><code>{fileText}</code></pre>
					</div>
				{:else}
					<p class="text-caption text-muted-foreground">Pick a workdir file to read it.</p>
				{/if}
			{/if}
		{/if}
	{/if}
</div>
