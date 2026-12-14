<script lang="ts">
	import { Badge } from '@ggml-org/llama-ui/ui/badge';
	import { Button } from '@ggml-org/llama-ui/ui/button';
	import { Input } from '@ggml-org/llama-ui/ui/input';
	import { AlertTriangle, Check, X } from '@lucide/svelte';
	import MarkdownContent from '#lib/components/app/content/MarkdownContent/MarkdownContent.svelte';
	import { swarmStore } from '#lib/stores/swarm.svelte.ts';

	let note = $state('');
	let submitted = $state(false);

	const pending = $derived(swarmStore.projection.pendingRerun);
	const visible = $derived(Boolean(pending) && !submitted && !swarmStore.isArchived);

	$effect(() => {
		if (!pending) {
			submitted = false;
		}
	});

	const from = $derived(pending ? String(pending.from || pending.stage || '') : '');
	const violations = $derived.by((): string[] => {
		if (!pending) return [];
		const value = pending.violations;
		if (Array.isArray(value)) return value.map((item) => String(item));
		return value ? [String(value)] : [];
	});
	const fixPrompt = $derived(pending ? String(pending.fix_prompt || '') : '');

	async function approve(): Promise<void> {
		if (submitted || swarmStore.actionBusy) return;
		submitted = true;
		await swarmStore.approveRerun(note.trim());
		note = '';
	}

	async function dismiss(): Promise<void> {
		if (submitted || swarmStore.actionBusy) return;
		submitted = true;
		await swarmStore.declineRerun();
		note = '';
	}
</script>

{#if visible}
	<div class="flex flex-col gap-2 rounded-md border border-[var(--line-warning-soft)] bg-[var(--surface-warning)] p-2.5">
		<div class="flex flex-wrap items-center gap-1.5">
			<AlertTriangle class="size-3.5 shrink-0 text-[var(--fg-warning)]" />
			<span class="min-w-0 flex-1 text-body-sm font-semibold text-foreground">Stage blocked — approve the fix?</span>
			<Badge variant="warning">{from || 'unknown stage'}</Badge>
		</div>

		{#if violations.length > 0}
			<div>
				<p class="mb-1 text-caption font-semibold text-foreground">Violations</p>
				<ul class="list-disc pl-4 text-caption text-muted-foreground">
					{#each violations as violation, index (index)}
						<li>{violation}</li>
					{/each}
				</ul>
			</div>
		{/if}

		{#if fixPrompt}
			<div>
				<p class="mb-1 text-caption font-semibold text-foreground">fix_prompt</p>
				<div class="rounded-md border border-border bg-card p-2">
					<MarkdownContent content={fixPrompt} />
				</div>
			</div>
		{/if}

		<Input bind:value={note} placeholder="Optional note for the rerun…" />

		<div class="flex flex-wrap items-center gap-1.5">
			<Button size="xs" disabled={submitted || swarmStore.actionBusy} onclick={() => void approve()}>
				<Check class="size-3" />
				Approve &amp; Fix
			</Button>
			<Button
				variant="outline"
				size="xs"
				disabled={submitted || swarmStore.actionBusy}
				onclick={() => void dismiss()}
			>
				<X class="size-3" />
				Dismiss
			</Button>
		</div>
	</div>
{/if}
