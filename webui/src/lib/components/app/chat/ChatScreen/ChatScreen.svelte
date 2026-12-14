<script lang="ts">
	import ChatScreenActionScrollDown from './ChatScreenActionScrollDown.svelte';
	import ChatScreenDialogsAndAlerts from './ChatScreenDialogsAndAlerts.svelte';
	import ChatScreenGreeting from './ChatScreenGreeting.svelte';
	import ChatScreenMobileHeader from './ChatScreenMobileHeader.svelte';
	import MarkdownContent from '#lib/components/app/content/MarkdownContent/MarkdownContent.svelte';
	import PendingApprovalCard from '#lib/components/app/swarm/PendingApprovalCard.svelte';
	import {
		ChatFormContextGauge,
		ChatMessages,
		ChatScreenDragOverlay,
		ChatScreenForm,
		ChatScreenServerError,
		ChatScreenStreamResumeStatus,
		ServerLoadingSplash
	} from '#lib/components/app/index.ts';
	import {
		CHAT_FORM_BOTTOM_OFFSET,
		CHAT_FORM_CHROME_FADE_MS,
		CHAT_FORM_EASE_OUT,
		CHAT_FORM_MOVE_IN_EASING,
		CHAT_FORM_MOVE_IN_MS,
		CHAT_FORM_MOVE_OUT_EASING,
		CHAT_FORM_MOVE_OUT_FADE_END,
		CHAT_FORM_MOVE_OUT_MS,
		CHAT_FORM_MOVE_SHIFT_PX,
		CHAT_FORM_MOVE_TO_BOTTOM_IN_MS,
		CHAT_FORM_MOVE_TO_BOTTOM_OUT_MS,
		ROUTES
	} from '#lib/constants/index.ts';
	import { MessageRole } from '#lib/enums/index.ts';
	import { useChatScreenActiveModel } from '#lib/hooks/use-chat-screen-active-model.svelte.ts';
	import { useChatScreenDragAndDrop } from '#lib/hooks/use-chat-screen-drag-and-drop.svelte.ts';
	import { useChatScreenFileUpload } from '#lib/hooks/use-chat-screen-file-upload.svelte.ts';
	import { useShowContextGauge } from '#lib/hooks/use-context-gauge.svelte.ts';
	import { useKeyboardShortcuts } from '#lib/hooks/use-keyboard-shortcuts.svelte.ts';
	import { createStickToBottom } from '#lib/hooks/use-stick-to-bottom.svelte.ts';
	import {
		chatStore,
		conversationsStore,
		deviceStore,
		serverStore,
		settingsStore,
		uiStore
	} from '#lib/stores/index.ts';
	import { swarmStore } from '#lib/stores/swarm.svelte.ts';
	import { parseFilesToMessageExtras } from '#lib/utils/browser-only.ts';
	import { disableScrollHandling, onNavigate } from '$app/navigation';
	import { page } from '$app/state';
	import { tick, untrack } from 'svelte';
	import { fade } from 'svelte/transition';

	let { showCenteredEmpty = false } = $props();

	// The Research Harness Gateway is the host: the chat screen renders the orchestrator thread and
	// routes every send to the swarm store instead of the stock chat store.
	const swarmMode = true;

	let emptyFileNames = $state<string[]>([]);
	let showDeleteDialog = $state(false);
	let showEmptyFileDialog = $state(false);
	let isEmpty = $derived(
		swarmMode
			? swarmStore.pendingNewRun ||
				(showCenteredEmpty &&
					swarmStore.projection.chatMessages.length === 0 &&
					!swarmStore.isBusy)
			: showCenteredEmpty && conversationsStore.activeMessages.length === 0 && !chatStore.isLoading
	);
	// where the form is drawn: follows `isEmpty` once the form has faded out
	let isFormCentered = $state(untrack(() => isEmpty));
	// it fades while it moves between the centered and bottom positions (see moveForm);
	// otherwise its position eases with the form expanding and collapsing
	let isFormMoving = $state(false);
	let isFormHeldAtBottom = $state(false);
	let isFormLifted = $derived(isFormCentered && !isFormHeldAtBottom);
	let formWrapper: HTMLElement | undefined = $state();
	let chatScreenForm: ChatScreenForm | undefined = $state();
	let activeErrorDialog = $derived(chatStore.errorDialogState);
	let isServerLoading = $derived(serverStore.loading);
	let hasPropsError = $derived(!!serverStore.error);
	let chatFormBottomPosition = $derived.by(() => {
		if (!deviceStore.isMobile) return CHAT_FORM_BOTTOM_OFFSET.desktop;

		if (deviceStore.isStandalone) return CHAT_FORM_BOTTOM_OFFSET.installedApp;

		if (deviceStore.isIOSSafari) return CHAT_FORM_BOTTOM_OFFSET.iosSafari;

		return CHAT_FORM_BOTTOM_OFFSET.phoneBrowser;
	});
	// how far the form floats in from the screen's sides on a phone (its wrapper's
	// left and right below); the expanded sheet insets its content by as much
	let chatFormSideInset = $derived(deviceStore.isStandalone ? '1rem' : '0.5rem');

	// The page is the scroller: it follows new content while the reader sits at
	// the bottom, and otherwise leaves their position alone.
	const stick = createStickToBottom();
	const showContextGauge = useShowContextGauge();
	let stickPin: HTMLDivElement | undefined = $state();
	const activeModel = useChatScreenActiveModel();
	const fileUpload = useChatScreenFileUpload({
		activeModelId: () => activeModel.activeModelId,
		capabilities: () => ({
			hasAudio: activeModel.hasAudioModality,
			hasVideo: activeModel.hasVideoModality,
			hasVision: activeModel.hasVisionModality
		})
	});
	const dragAndDrop = useChatScreenDragAndDrop({
		onDrop: fileUpload.handleFileUpload
	});
	const { handleKeydown } = useKeyboardShortcuts({
		deleteActiveConversation: () => {
			if (conversationsStore.activeConversation) {
				showDeleteDialog = true;
			}
		}
	});

	async function handleDeleteConfirm() {
		const conversation = conversationsStore.activeConversation;

		if (conversation) {
			await conversationsStore.deleteConversation(conversation.id);
		}

		showDeleteDialog = false;
	}

	async function handleSendMessage(message: string, files?: ChatUploadedFile[]): Promise<boolean> {
		if (swarmMode) {
			if (swarmStore.isBusy) return await swarmStore.steerThread('orchestrator', message);

			return await swarmStore.sendTurn(message);
		}

		// before the cleared form collapses: it fades into the conversation from the bottom
		isFormHeldAtBottom = isEmpty && uiStore.isComposerExpanded;

		try {
			return await sendMessage(message, files);
		} finally {
			// the send failed or was refused: the new chat stays, and so may the centering
			if (isEmpty) isFormHeldAtBottom = false;
		}
	}

	async function sendMessage(message: string, files?: ChatUploadedFile[]): Promise<boolean> {
		const plainFiles = files ? $state.snapshot(files) : undefined;
		const result = plainFiles
			? await parseFilesToMessageExtras(plainFiles, activeModel.activeModelId ?? undefined)
			: undefined;

		if (result?.emptyFiles && result.emptyFiles.length > 0) {
			emptyFileNames = result.emptyFiles;
			showEmptyFileDialog = true;

			if (files) {
				const emptyFileNamesSet = new Set(result.emptyFiles);

				fileUpload.uploadedFiles = fileUpload.uploadedFiles.filter(
					(file) => !emptyFileNamesSet.has(file.name)
				);
			}

			return false;
		}

		// Sending glides to the bottom; a new conversation's first message lands at the top instead
		const sendLanding = conversationsStore.activeConversation ? null : { id: null };

		if (sendLanding) {
			landing = sendLanding;
			stick.holdForLanding();
		} else {
			stick.glideToBottom();
		}

		try {
			await chatStore.sendMessage(message, result?.extras);
		} finally {
			// the send ended without its message landing (it failed or was aborted)
			if (sendLanding && landing === sendLanding) {
				landing = null;
				stick.releaseLanding();
			}
		}

		return true;
	}

	let lastScrolledConversationId: string | null = null;
	/** The new conversation a send is landing in; its id is set once it shows up. */
	let landing: { id: string | null } | null = null;

	// Every navigation lands anew: this screen outlives its routes, so coming
	// back to the conversation it last landed on (via the new-chat screen)
	// must not count as already landed. The landing also owns the scroll
	// position, so SvelteKit's own reset (or restore, on back/forward) would
	// only move the previous conversation, still on screen, to its top.
	onNavigate((navigation) => {
		lastScrolledConversationId = null;

		if (landing?.id && navigation.to?.params?.id !== landing.id) landing = null;

		if (navigation.to?.params?.id) disableScrollHandling();
	});

	// Lands at the bottom of a conversation the first time its messages render.
	// The resize observer keeps it there while the list settles (lazy rows,
	// syntax highlighting, images) without polling for a stable height.
	async function handleMessagesReady(messageCount: number) {
		const id = conversationsStore.activeConversation?.id ?? null;

		// the conversation a send creates is the first one to show up after it
		if (landing && !landing.id) landing.id = id;

		const isLanding = !!id && landing?.id === id;

		// the reply's row comes after the first message: that message is on the page
		if (
			isLanding &&
			conversationsStore.activeMessages.some((m) => m.role === MessageRole.ASSISTANT)
		) {
			landing = null;
			stick.releaseLanding();
		}

		if (messageCount === 0 || !id || id === lastScrolledConversationId) return;

		lastScrolledConversationId = id;
		await tick();

		// the first message stays at the top, where the page put it
		if (isLanding) return;

		stick.scrollToBottom();
	}

	/**
	 * Moves the form between its centered and bottom positions: it fades out
	 * where it is, drifting toward where it goes, and fades
	 * back in from the other side once it is there. Reduced motion keeps only
	 * the fade. Re-reads `isEmpty` after each move, so a flip back mid-move
	 * ends where the screen is. A phone keeps the form at the bottom either way, so there it
	 * only switches, at once.
	 */
	async function moveForm() {
		if (isFormMoving) return;

		if (deviceStore.isMobile) {
			isFormCentered = isEmpty;
			isFormHeldAtBottom = false;

			return;
		}

		isFormMoving = true;

		while (formWrapper && isFormCentered !== isEmpty) {
			const toCenter = isEmpty;
			const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;
			const shift = reduceMotion ? 0 : (toCenter ? -1 : 1) * CHAT_FORM_MOVE_SHIFT_PX;
			const shown = { opacity: 1, transform: 'translateY(0)' };
			// `transform` moves the form on top of the offset that centers it
			const leave = formWrapper.animate(
				[
					shown,
					{
						offset: CHAT_FORM_MOVE_OUT_FADE_END,
						opacity: 0,
						transform: `translateY(${shift * CHAT_FORM_MOVE_OUT_FADE_END}px)`
					},
					{ opacity: 0, transform: `translateY(${shift}px)` }
				],
				{
					duration: toCenter ? CHAT_FORM_MOVE_OUT_MS : CHAT_FORM_MOVE_TO_BOTTOM_OUT_MS,
					easing: CHAT_FORM_MOVE_OUT_EASING,
					fill: 'forwards'
				}
			);

			await leave.finished.catch(() => {});

			isFormCentered = toCenter;
			await tick();
			// lay the new position out while the bottom transition is off, so it does not slide
			formWrapper?.getBoundingClientRect();

			// cancelled in the same frame the entry starts, so it never flashes
			leave.cancel();
			formWrapper?.animate([{ opacity: 0, transform: `translateY(${-shift}px)` }, shown], {
				duration: toCenter ? CHAT_FORM_MOVE_IN_MS : CHAT_FORM_MOVE_TO_BOTTOM_IN_MS,
				easing: CHAT_FORM_MOVE_IN_EASING
			});
		}

		isFormCentered = isEmpty;
		isFormMoving = false;
		isFormHeldAtBottom = false;
	}

	$effect(() => {
		if (isEmpty !== isFormCentered) untrack(() => void moveForm());
	});

	function handleErrorDialogOpenChange(open: boolean) {
		if (!open) {
			chatStore.dismissErrorDialog();
		}
	}

	function pillStatusClass(status: string): string {
		if (status === 'ok') return 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400';
		if (status === 'warn') return 'bg-amber-500/15 text-amber-600 dark:text-amber-400';
		if (status === 'block') return 'bg-red-500/15 text-red-600 dark:text-red-400';

		return 'bg-muted text-muted-foreground';
	}

	$effect(() => {
		stick.setEnabled(!settingsStore.config.disableAutoScroll);
	});

	$effect(() => {
		stick.attach(document.documentElement, document.body, stickPin);

		return () => stick.detach();
	});

	// the form growing (the editor expanding, more lines) keeps the latest message
	// in view above it while the reader sits at the bottom
	$effect(() => {
		if (formWrapper) return stick.followSizeOf(formWrapper);
	});
</script>

{#if dragAndDrop.isDragOver}
	<ChatScreenDragOverlay />
{/if}

<svelte:window onkeydown={handleKeydown} onscroll={() => stick.handleScroll()} />

{#if isServerLoading}
	<ServerLoadingSplash />
{:else}
	<div
		style:--chat-form-bottom-position={chatFormBottomPosition}
		style:--chat-form-side-inset={chatFormSideInset}
		class={[
			'chat-screen flex grow flex-col min-h-[calc(100dvh-1rem)] md:min-h-[calc(100dvh-var(--chat-tabs-offset,0px))] px-4 md:py-0 pt-(--page-top) pb-48',
			// a chat's form row reaches the window's bottom (it pads itself, see ChatForm). By where
			// the form is drawn, not by the route: that changes while the form is still in view
			isFormCentered ? 'md:pb-4' : 'md:pb-0',
			// the lifted form's row hangs below it; measured from the sticky form's place at the
			// bottom, it would make an empty page scroll
			isFormLifted && 'md:overflow-y-clip'
		]}
		ondragenter={dragAndDrop.dragHandlers.dragenter}
		ondragleave={dragAndDrop.dragHandlers.dragleave}
		ondragover={dragAndDrop.dragHandlers.dragover}
		ondrop={dragAndDrop.dragHandlers.drop}
		role="main"
	>
		<!-- the Research Harness orchestrator's own header: current run, provider/model and the two
		     controls that open settings or dock the swarm pane -->
		{#if swarmMode}
			<div
				class="sticky top-0 z-20 -mx-4 mb-2 flex flex-wrap items-center gap-2 border-b border-border/60 bg-background/85 px-4 py-2 backdrop-blur max-md:pl-14"
			>
				<span class="text-caption-sm font-medium">Research Harness Orchestrator</span>

				{#if swarmStore.pendingNewRun}
					<span
						class="rounded-full bg-primary/15 px-1.5 py-0.5 text-[0.625rem] uppercase tracking-wide text-primary"
					>
						NEW RUN
					</span>
				{:else if swarmStore.isArchived}
					<span
						class="rounded-full bg-muted px-1.5 py-0.5 text-[0.625rem] uppercase tracking-wide text-muted-foreground"
					>
						ARCHIVED
					</span>
				{:else}
					<span
						class="rounded-full bg-emerald-500/15 px-1.5 py-0.5 text-[0.625rem] uppercase tracking-wide text-emerald-600 dark:text-emerald-400"
					>
						LIVE
					</span>
				{/if}

				{#if !swarmStore.pendingNewRun && swarmStore.runId}
					<span
						class="max-w-40 truncate font-mono text-caption-sm text-muted-foreground"
						title={swarmStore.runId}
					>
						{swarmStore.runId}
					</span>
				{/if}

				<button
					type="button"
					class="max-w-xs truncate rounded-md px-1.5 py-0.5 text-caption-sm text-muted-foreground transition-colors hover:bg-foreground/5 hover:text-foreground"
					title="Configure provider, model, and intelligence tiers"
					onclick={() => (swarmStore.settingsOpen = true)}
				>
					{swarmStore.provider || 'no provider'}{swarmStore.model
						? ` · ${swarmStore.model}`
						: ''}
				</button>

				<div class="ml-auto flex items-center gap-1">
					<button
						type="button"
						class={[
							'rounded-md px-2 py-1 text-caption-sm transition-colors hover:bg-foreground/5 hover:text-foreground',
							swarmStore.isPaneOpen
								? 'bg-foreground/8 font-medium text-foreground'
								: 'text-muted-foreground'
						]}
						title="Toggle Team pane (Alt+S)"
						onclick={() => swarmStore.togglePane()}
					>
						Team
					</button>
				</div>
			</div>

			{#if swarmStore.error}
				<div
					class="mb-2 flex items-start gap-3 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-caption-sm text-destructive"
					role="alert"
				>
					<span class="min-w-0 flex-1 whitespace-pre-wrap">{swarmStore.error}</span>
					<button
						class="shrink-0 rounded-md px-1.5 py-0.5 font-medium hover:bg-destructive/10"
						onclick={() => (swarmStore.error = null)}
					>
						Dismiss
					</button>
				</div>
			{/if}
		{/if}
		<!-- a phone pins the gauge to the top right, across from the menu toggle; like the toggle,
		     it steps aside while the expanded chat form covers the screen and its collapse key -->
		{#if !swarmMode && deviceStore.isMobile && showContextGauge.current && !uiStore.isComposerExpanded}
			<div transition:fade={{ duration: CHAT_FORM_CHROME_FADE_MS }}>
				<ChatFormContextGauge
					class="sidebar-reveal-pin-top fixed top-(--corner-control-top) right-4 z-20"
					corner
				/>
			</div>
		{/if}

		<!-- a phone's chat shows its title and working directory between the corner keys; a new
		     chat has neither yet, and offers the directory in the + menu instead. Like the keys,
		     it steps aside while the expanded chat form covers the screen -->
		{#if deviceStore.isMobile && page.params.id && !uiStore.isComposerExpanded}
			<div transition:fade={{ duration: CHAT_FORM_CHROME_FADE_MS }}>
				<ChatScreenMobileHeader
					onWorkingDirectoryClick={() => chatScreenForm?.openWorkingDirectoryPicker()}
				/>
			</div>
		{/if}

		{#if !isEmpty}
			{#if swarmMode}
				<div class="max-w-3xl mx-auto w-full flex flex-col gap-4 py-4">
					{#each swarmStore.projection.chatMessages as entry (entry.id)}
						{#if entry.role === 'user'}
							<div class="flex justify-end">
								<div class="bg-muted rounded-2xl px-4 py-2.5 text-body whitespace-pre-wrap">
									{entry.text}
								</div>
							</div>
						{:else}
							<div class="flex flex-col gap-2">
								{#if entry.thinking?.trim()}
									<details
										class="rounded-lg border border-border/50 bg-muted/20"
										open={Boolean(entry.streaming && !entry.text.trim())}
									>
										<summary
											class="cursor-pointer select-none px-2.5 py-1 text-caption-sm text-muted-foreground hover:text-foreground"
										>
											{entry.streaming && !entry.text.trim() ? 'Thinking…' : 'Thinking'}
										</summary>
										<div
											class="max-h-60 overflow-auto border-t border-border/40 px-2.5 py-2 text-caption-sm whitespace-pre-wrap text-muted-foreground"
										>
											{entry.thinking.trim()}
										</div>
									</details>
								{/if}

								{#if entry.notes && entry.notes.length > 0}
									<details
										class="rounded-lg border border-border/50 bg-muted/20"
										open={Boolean(entry.streaming && !entry.text.trim())}
									>
										<summary
											class="cursor-pointer select-none px-2.5 py-1 text-caption-sm text-muted-foreground hover:text-foreground"
										>
											Progress ({entry.notes.length})
										</summary>
										<div
											class="flex flex-col gap-2 border-t border-border/40 px-2.5 py-2 text-caption-sm text-muted-foreground"
										>
											{#each entry.notes as note}
												<div class="whitespace-pre-wrap">{note}</div>
											{/each}
										</div>
									</details>
								{/if}

								<MarkdownContent content={entry.text || (entry.streaming ? '...' : '')} />

								{#if entry.pills.length > 0}
									<details class="group/activity rounded-lg border border-border/60 bg-muted/30">
										<summary
											class="cursor-pointer select-none px-2 py-1 text-caption-sm text-muted-foreground hover:text-foreground"
										>
											Activity ({entry.pills.length})
										</summary>

										<div class="flex flex-col gap-1 px-2 pb-2">
											{#each entry.pills as pill (pill.id)}
												<div class="flex items-start gap-2 text-caption-sm">
													<span class="min-w-0 flex-1">
														<span class="font-medium">{pill.label}</span>
														{#if pill.detail}
															<span class="text-muted-foreground"> · {pill.detail}</span>
														{/if}
													</span>

													<span
														class={[
															'shrink-0 rounded-full px-1.5 py-0.5 text-[0.625rem] uppercase tracking-wide',
															pillStatusClass(pill.status)
														]}
													>
														{pill.status}
													</span>
												</div>
											{/each}
										</div>
									</details>
								{/if}

								{#if entry.validationWarnings && entry.validationWarnings.length > 0}
									<div
										class="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-caption-sm text-amber-700 dark:text-amber-300"
									>
										<div class="font-medium">Validation warnings</div>

										{#each entry.validationWarnings as warning}
											<div class="whitespace-pre-wrap">{warning}</div>
										{/each}
									</div>
								{/if}
							</div>
						{/if}
					{/each}
				</div>
			{:else}
				<ChatMessages
					messages={conversationsStore.activeMessages}
					onMessagesReady={handleMessagesReady}
				/>
			{/if}
		{/if}

		<!-- the scroll anchor that keeps the page at its bottom, see createStickToBottom -->
		<div bind:this={stickPin} aria-hidden="true" class="stick-to-bottom-pin"></div>

		<div
			bind:this={formWrapper}
			style:--chat-form-resize-ease={isFormLifted ? CHAT_FORM_EASE_OUT : undefined}
			style:padding-top="var(--chat-form-padding-top)"
			class={[
				// moves between the centered and bottom positions with a fade (see moveForm), at
				// the same height in the page, so the messages never shift
				'group/chat-form-host pointer-events-none md:sticky fixed mt-auto max-md:z-10',
				// a phone holds it in place on screen while the page is slid aside
				deviceStore.isMobile && 'sidebar-reveal-pin-bottom',
				// on a phone the expanded form is a sheet: flush with the screen's sides and bottom
				uiStore.isComposerExpanded
					? 'bottom-0 right-0 left-0'
					: deviceStore.isStandalone
						? 'bottom-6 right-4 left-4'
						: deviceStore.isIOSSafari
							? 'bottom-2 left-2 right-2'
							: 'bottom-3 right-2 left-2',
				// Lifted on a new chat until the resting card's top edge is on the screen's middle,
				// by its sticky bottom offset and not a translate, which a quick reversal starts a
				// frame ahead of the card's height
				isFormLifted && 'md:[--chat-form-drop:calc(50dvh-1rem-var(--chat-form-resting-height))]',
				isFormLifted && !uiStore.isComposerExpanded
					? 'md:bottom-[calc(var(--chat-form-drop)+1rem)]'
					: // the row under the form reaches the bottom and pads itself (see ChatForm)
						'md:bottom-0',
				!isFormMoving &&
					'transition-[left,right,bottom] duration-400 ease-[var(--chat-form-resize-ease,cubic-bezier(0.3,1.12,0.5,1))] max-md:transition-none motion-reduce:transition-none'
			]}
			data-chat-form-lifted={isFormLifted || undefined}
		>
			<ChatScreenGreeting
				faded={uiStore.isComposerExpanded}
				instant={deviceStore.isMobile}
				isEmpty={isFormLifted}
				subtitle={swarmMode
					? 'Send a task, bug, repo path, or question to start a run'
					: undefined}
				title={swarmMode ? 'Research Harness Orchestrator' : undefined}
			/>

			<ChatScreenServerError />

			{#if page.params.id}
				<ChatScreenStreamResumeStatus />
			{/if}

			<div class="pointer-events-none flex flex-col gap-6 items-center w-full">
				{#if stick.farFromBottom && page.route.id === ROUTES.CHAT && page.params.id}
					<ChatScreenActionScrollDown onclick={() => stick.scrollToBottom('smooth')} />
				{/if}
			</div>

			{#if swarmMode}
				{#if swarmStore.isBusy}
					<div
						class="pointer-events-auto mx-auto mb-2 flex w-full max-w-3xl items-center justify-between gap-2 rounded-lg border border-border/60 bg-muted/40 px-3 py-1.5 text-caption-sm"
					>
						<span class="text-muted-foreground">Live steer → Orchestrator</span>

						<button
							class="rounded-md px-2 py-0.5 font-medium text-muted-foreground hover:bg-foreground/5 hover:text-foreground"
							onclick={() => swarmStore.abort()}
						>
							Abort
						</button>
					</div>
				{/if}

				<div class="pointer-events-auto mx-auto w-full max-w-3xl">
					<PendingApprovalCard />
				</div>
			{/if}

			<ChatScreenForm
				bind:this={chatScreenForm}
				bind:uploadedFiles={fileUpload.uploadedFiles}
				swarmMode={true}
				class="pointer-events-auto conversation-chat-form"
				disabled={hasPropsError || (swarmStore.isArchived && !swarmStore.pendingNewRun)}
				isAttaching={fileUpload.isReadingMention}
				isLoading={swarmStore.isBusy}
				onFileMention={fileUpload.handleFileMention}
				onFileRemove={fileUpload.handleFileRemove}
				onFileUpload={fileUpload.handleFileUpload}
				onMessageChange={fileUpload.syncFileMentions}
				onSend={handleSendMessage}
				onStop={() => swarmStore.abort()}
				placeholder={swarmStore.isBusy
					? 'Live steer → Orchestrator...'
					: 'Message Orchestrator...'}
			/>
		</div>
	</div>
{/if}

<ChatScreenDialogsAndAlerts
	{activeErrorDialog}
	{emptyFileNames}
	{fileUpload}
	{handleDeleteConfirm}
	{handleErrorDialogOpenChange}
	{showDeleteDialog}
	{showEmptyFileDialog}
/>
