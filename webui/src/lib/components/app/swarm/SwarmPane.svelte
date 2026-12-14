<script lang="ts">
	import { Badge } from '@ggml-org/llama-ui/ui/badge';
	import { Button } from '@ggml-org/llama-ui/ui/button';
	import * as Tabs from '@ggml-org/llama-ui/ui/tabs';
	import { X, AlertTriangle } from '@lucide/svelte';
	import { swarmStore, type SwarmTabId } from '#lib/stores/swarm.svelte.ts';
	import BoardTab from './BoardTab.svelte';
	import GraphTab from './GraphTab.svelte';
	import MembersTab from './MembersTab.svelte';
	import OverviewTab from './OverviewTab.svelte';

	const TABS: Array<{ id: SwarmTabId; label: string }> = [
		{ id: 'overview', label: 'Overview' },
		{ id: 'board', label: 'Board' },
		{ id: 'members', label: 'Members' },
		{ id: 'graph', label: 'Graph' }
	];

	let dragging = $state(false);

	const providerModel = $derived(
		[swarmStore.provider, swarmStore.model].filter(Boolean).join(' · ') || 'no provider · model'
	);

	function startResize(event: PointerEvent): void {
		if (event.button !== 0) return;
		dragging = true;
		(event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
		event.preventDefault();
	}

	function onResize(event: PointerEvent): void {
		if (!dragging) return;
		swarmStore.setPaneWidth(window.innerWidth - event.clientX);
	}

	function stopResize(event: PointerEvent): void {
		if (!dragging) return;
		dragging = false;
		const target = event.currentTarget as HTMLElement;
		if (target.hasPointerCapture(event.pointerId)) target.releasePointerCapture(event.pointerId);
	}

	function onResizeKey(event: KeyboardEvent): void {
		const step = event.shiftKey ? 48 : 16;
		if (event.key === 'ArrowLeft') swarmStore.setPaneWidth(swarmStore.paneWidth + step);
		else if (event.key === 'ArrowRight') swarmStore.setPaneWidth(swarmStore.paneWidth - step);
		else return;
		event.preventDefault();
	}

	function setTab(value: string): void {
		swarmStore.activeTab = value as SwarmTabId;
	}
</script>

{#if swarmStore.isPaneOpen}

	<button
		type="button"
		class="fixed inset-0 z-30 bg-foreground/20 backdrop-blur-[1px] lg:hidden"
		aria-label="Close team pane"
		onclick={() => swarmStore.togglePane()}
	></button>

	<aside
		class="relative flex h-dvh shrink-0 flex-col border-l border-border bg-background max-lg:fixed max-lg:inset-y-0 max-lg:right-0 max-lg:z-40 max-lg:max-h-dvh max-lg:w-full! max-lg:max-w-[520px] max-lg:shadow-2xl lg:sticky lg:top-0 lg:w-[var(--swarm-width)]"
		style:--swarm-width="{swarmStore.paneWidth}px"
		style:width="{swarmStore.paneWidth}px"
		aria-label="Research Harness team pane"
	>

		<button
			type="button"
			class="absolute inset-y-0 left-0 z-10 hidden w-1.5 cursor-col-resize border-0 bg-transparent p-0 hover:bg-border focus-visible:bg-border lg:block"
			aria-label="Resize team pane"
			title="Drag to resize the team pane"
			onpointerdown={startResize}
			onpointermove={onResize}
			onpointerup={stopResize}
			onpointercancel={stopResize}
			onkeydown={onResizeKey}
		></button>

		{#if swarmStore.error}
			<div
				role="alert"
				class="flex items-start gap-2 border-b border-destructive/40 bg-destructive/10 px-3 py-1.5 text-caption text-foreground"
			>
				<AlertTriangle class="mt-0.5 size-3.5 shrink-0 text-destructive" />
				<span class="min-w-0 flex-1 break-words">{swarmStore.error}</span>
				<button
					type="button"
					class="shrink-0 rounded-md p-0.5 text-muted-foreground hover:bg-muted hover:text-foreground"
					aria-label="Dismiss error"
					title="Dismiss error"
					onclick={() => (swarmStore.error = null)}
				>
					<X class="size-3.5" />
				</button>
			</div>
		{/if}

		<header class="flex flex-col gap-2 border-b border-border bg-card px-3 pt-3 pb-2">
			<div class="flex items-start gap-2">
				<div class="min-w-0 flex-1">
					<div class="flex min-w-0 items-center gap-2">
						<span
							class="truncate text-body-sm font-semibold text-foreground"
							title={swarmStore.runId ? `${swarmStore.projection.goal || swarmStore.runLabel(swarmStore.runId)} (${swarmStore.runId})` : ''}
						>
							{swarmStore.projection.goal || (swarmStore.runId ? swarmStore.runLabel(swarmStore.runId) : 'no run')}
						</span>
						<Badge variant={swarmStore.isArchived ? 'secondary' : 'success'} class="shrink-0">
							{swarmStore.isArchived ? 'ARCHIVED' : 'LIVE'}
						</Badge>
					</div>
					<p class="mt-0.5 truncate text-caption text-muted-foreground" title={providerModel}>
						{providerModel}
					</p>
				</div>
				<Button
					variant="ghost"
					size="icon-sm"
					class="shrink-0"
					aria-label="Close team pane"
					onclick={() => swarmStore.togglePane()}
				>
					<X />
				</Button>
			</div>

			<Tabs.Root value={swarmStore.activeTab} onValueChange={(value) => setTab(value as string)} class="w-full">
				<Tabs.List class="w-full" variant="default">
					{#each TABS as tab (tab.id)}
						<Tabs.Trigger value={tab.id} class="flex-1 px-2">
							{tab.label}
						</Tabs.Trigger>
					{/each}
				</Tabs.List>
			</Tabs.Root>
		</header>

		{#if swarmStore.isReplaying}
			<div
				class="flex items-center justify-between gap-2 border-b border-border bg-muted px-3 py-1.5 text-caption text-foreground"
			>
				<span class="truncate">
					Replaying seq <span class="font-mono tabular-nums">{swarmStore.scrubSeq}</span>/{swarmStore.maxSeq}
				</span>
				<Button variant="outline" size="xs" onclick={() => swarmStore.jumpToLive()}>Jump to Live</Button>
			</div>
		{/if}

		<div class="min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
			{#if swarmStore.activeTab === 'overview'}
				<OverviewTab />
			{:else if swarmStore.activeTab === 'board'}
				<BoardTab />
			{:else if swarmStore.activeTab === 'members'}
				<MembersTab />
			{:else}
				<GraphTab />
			{/if}
		</div>
	</aside>
{/if}
