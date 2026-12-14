<script lang="ts">
	import { Badge } from '@ggml-org/llama-ui/ui/badge';
	import { Button } from '@ggml-org/llama-ui/ui/button';
	import {
		Dialog,
		DialogBody,
		DialogContent,
		DialogDescription,
		DialogFooter,
		DialogHeader,
		DialogTitle
	} from '@ggml-org/llama-ui/ui/dialog';
	import { Input } from '@ggml-org/llama-ui/ui/input';
	import { Separator } from '@ggml-org/llama-ui/ui/separator';
	import { Switch } from '@ggml-org/llama-ui/ui/switch';
	import { Save, X } from '@lucide/svelte';
	import { swarmStore, type SwarmConfig } from '#lib/stores/swarm.svelte.ts';

	type FullConfig = SwarmConfig & {
		tier_efforts?: Record<string, string>;
		tier_efforts_raw?: string;
		role_tiers_raw?: string;
		tier_models_raw?: string;
	};

	const PROVIDERS = [
		'command-code',
		'openai',
		'anthropic',
		'openrouter',
		'deepseek',
		'google',
		'local',
		'ollama',
		'custom'
	] as const;
	const KNOWN_PROVIDERS = [
		'command-code',
		'openai',
		'anthropic',
		'openrouter',
		'deepseek',
		'google',
		'local',
		'ollama'
	];
	const ROLES = [
		'orchestrator',
		'auditor',
		'prd_spec',
		'implementation',
		'qa',
		'experiment',
		'research',
		'friction'
	];
	const BUDGET_ROLES = ['orchestrator', 'research', 'prd_spec', 'experiment', 'implementation', 'qa'];
	const TIERS = ['fast', 'balanced', 'deep'];
	const EFFORTS = ['', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh'];

	const FIELD_CLASS =
		'h-control-md w-full rounded-md border border-border bg-background px-2 text-body-sm text-foreground outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:opacity-50';

	let saving = $state(false);
	let saveNote = $state('');

	let providerChoice = $state('command-code');
	let customProvider = $state('');
	let baseUrl = $state('');
	let apiKey = $state('');
	let clearKey = $state(false);
	let model = $state('');
	let thinkingEffort = $state('');
	let roleTiers = $state<Record<string, string>>({});
	let tierFast = $state('');
	let tierBalanced = $state('');
	let tierDeep = $state('');
	let tierEfforts = $state<Record<string, string>>({ fast: '', balanced: '', deep: '' });
	let autoRerun = $state(false);
	let llmAudit = $state(true);
	let webSearch = $state(true);
	let frictionAudit = $state(false);
	let qaImplCapEnabled = $state(true);
	let maxQaImplCycles = $state(3);
	let maxReruns = $state(2);
	let roleToolBudgets = $state<Record<string, string>>({});
	let roots = $state<string[]>([]);
	let rootInput = $state('');
	let gateway = $state(swarmStore.gatewayUrlValue);

	const cfg = $derived(swarmStore.config as FullConfig | null);
	const hasApiKey = $derived(Boolean(cfg?.has_api_key));

	function parseKv(raw: unknown): Record<string, string> {
		if (raw && typeof raw === 'object') {
			return Object.fromEntries(
				Object.entries(raw as Record<string, unknown>).map(([key, value]) => [String(key), String(value)])
			);
		}
		const text = String(raw ?? '').trim();
		if (!text) return {};
		if (text.startsWith('{')) {
			try {
				const parsed = JSON.parse(text);
				if (parsed && typeof parsed === 'object') return parseKv(parsed);
			} catch {

			}
		}
		const out: Record<string, string> = {};
		for (const part of text.split(',')) {
			const [key, ...rest] = part.split('=');
			if (key?.trim()) out[key.trim()] = rest.join('=').trim();
		}
		return out;
	}

	function endpointOf(config: FullConfig, provider: string): string {
		if (provider === 'local') return config.local_url || '';
		if (provider === 'ollama') return config.ollama_url || '';
		return config.openai_base_url || '';
	}

	function modelOf(config: FullConfig, provider: string): string {
		if (provider === 'command-code') return config.model || '';
		if (provider === 'local') return config.local_model || '';
		if (provider === 'ollama') return config.ollama_model || '';
		return config.openai_model || '';
	}

	function baseUrlPlaceholder(provider: string): string {
		if (provider === 'local') return 'http://127.0.0.1:8080/v1';
		if (provider === 'ollama') return 'http://127.0.0.1:11434';
		return 'Optional custom /v1 endpoint';
	}

	function tierEffortDefaultLabel(tier: string): string {
		if (thinkingEffort) return `Global (${thinkingEffort})`;
		const resolved = cfg?.tier_efforts?.[tier];
		if (resolved) return `Default (${resolved})`;
		return 'Model default';
	}

	function hydrate(config: FullConfig): void {
		const known = KNOWN_PROVIDERS.includes(config.provider);
		providerChoice = known ? config.provider : 'custom';
		customProvider = known ? '' : config.provider || '';
		baseUrl = endpointOf(config, config.provider);
		model = modelOf(config, config.provider);
		thinkingEffort = config.thinking_effort || '';
		apiKey = '';
		clearKey = false;
		roleTiers = { ...(config.role_tiers ?? {}) };
		tierFast = config.tier_fast || '';
		tierBalanced = config.tier_balanced || '';
		tierDeep = config.tier_deep || '';
		tierEfforts = { fast: '', balanced: '', deep: '', ...parseKv(config.tier_efforts_raw) };
		autoRerun = Boolean(config.auto_rerun);
		llmAudit = Boolean(config.llm_audit);
		webSearch = Boolean(config.enable_web_search);
		frictionAudit = Boolean(config.enable_friction_audit);
		const rawCycles = Number(config.max_qa_impl_cycles ?? 3);
		qaImplCapEnabled = rawCycles > 0;
		maxQaImplCycles = rawCycles > 0 ? rawCycles : 3;
		maxReruns = Number(config.max_reruns ?? 2);
		roleToolBudgets = parseKv(config.role_tool_budgets_raw);
		roots = [...(config.roots ?? [])];
		rootInput = '';
		gateway = swarmStore.gatewayUrlValue;
		saveNote = '';
	}

	$effect(() => {
		if (!swarmStore.settingsOpen) return;
		void swarmStore.loadConfig();
	});

	$effect(() => {
		const config = cfg;
		if (!config || !swarmStore.settingsOpen) return;
		hydrate(config);
	});

	function chooseProvider(value: string): void {
		providerChoice = value;
		const config = cfg;
		if (!config || value === 'custom') return;
		baseUrl = endpointOf(config, value);
		model = modelOf(config, value);
	}

	function setRoleTier(role: string, value: string): void {
		roleTiers = { ...roleTiers, [role]: value };
	}

	function setTierEffort(tier: string, value: string): void {
		tierEfforts = { ...tierEfforts, [tier]: value };
	}

	function addRoot(): void {
		const value = rootInput.trim();
		if (!value) return;
		if (!roots.includes(value)) roots = [...roots, value];
		rootInput = '';
	}

	function removeRoot(value: string): void {
		roots = roots.filter((root) => root !== value);
	}

	async function save(): Promise<void> {
		const provider = providerChoice === 'custom' ? customProvider.trim() : providerChoice;
		if (!provider) {
			saveNote = 'Provider is required.';
			return;
		}
		saving = true;
		saveNote = '';
		const prevGateway = swarmStore.gatewayUrlValue;
		swarmStore.setGatewayBase(gateway);
		if (swarmStore.gatewayUrlValue !== prevGateway) {
			swarmStore.connect();
			void swarmStore.loadConfig();
		}
		const payload: Record<string, unknown> = {
			provider,
			base_url: baseUrl.trim(),
			model: model.trim(),
			thinking_effort: thinkingEffort,
			role_tiers: roleTiers,
			tier_fast: tierFast.trim(),
			tier_balanced: tierBalanced.trim(),
			tier_deep: tierDeep.trim(),
			tier_efforts: tierEfforts,
			auto_rerun: autoRerun,
			llm_audit: llmAudit,
			enable_web_search: webSearch,
			enable_friction_audit: frictionAudit,
			max_reruns: Math.max(0, Math.round(Number(maxReruns) || 0)),
			max_qa_impl_cycles: qaImplCapEnabled ? Math.max(1, Math.round(Number(maxQaImplCycles) || 3)) : 0,
			role_tool_budgets: Object.fromEntries(
				Object.entries(roleToolBudgets)
					.map(([k, v]) => [k, String(v ?? '').trim()])
					.filter(([, v]) => v !== '')
			),
			roots
		};
		if (apiKey.trim()) payload.api_key = apiKey.trim();
		if (clearKey) payload.clear_api_key = true;
		await swarmStore.saveConfig(payload);
		saving = false;
		if (swarmStore.error) {
			saveNote = swarmStore.error;
			return;
		}
		swarmStore.settingsOpen = false;
	}
</script>

<Dialog bind:open={swarmStore.settingsOpen}>
	<DialogContent variant="panel" class="sm:max-w-2xl">
		<DialogHeader variant="bar">
			<DialogTitle>Research Harness Config</DialogTitle>
			{#if cfg}
				<Badge variant="outline">{cfg.provider || 'no provider'}</Badge>
			{/if}
		</DialogHeader>

		<DialogBody class="flex flex-col gap-4">
			<DialogDescription class="text-caption text-muted-foreground">
				Changes are sent to the gateway's <span class="font-mono">/api/config</span>. API keys stay
				session-only and are never returned by the server.
			</DialogDescription>

			<section class="flex flex-col gap-2">
				<h3 class="text-body-sm font-semibold text-foreground">Endpoint &amp; Model</h3>
				<div class="grid gap-2 sm:grid-cols-2">
					<label class="flex flex-col gap-1 text-caption text-muted-foreground">
						Provider
						<select
							class={FIELD_CLASS}
							value={providerChoice}
							onchange={(event) => chooseProvider(event.currentTarget.value)}
						>
							{#each PROVIDERS as option (option)}
								<option value={option}>{option}</option>
							{/each}
						</select>
					</label>

					{#if providerChoice === 'custom'}
						<label class="flex flex-col gap-1 text-caption text-muted-foreground">
							Custom provider
							<Input bind:value={customProvider} placeholder="provider id" />
						</label>
					{:else}
						<label class="flex flex-col gap-1 text-caption text-muted-foreground">
							Base URL
							<Input bind:value={baseUrl} placeholder={baseUrlPlaceholder(providerChoice)} />
						</label>
					{/if}

					{#if providerChoice === 'custom'}
						<label class="flex flex-col gap-1 text-caption text-muted-foreground">
							Base URL
							<Input bind:value={baseUrl} placeholder="https://api.example.com/v1" />
						</label>
					{/if}

					<label class="flex flex-col gap-1 text-caption text-muted-foreground">
						Model
						<Input bind:value={model} placeholder="model id (e.g. gpt-4.1, claude-sonnet-4)" />
					</label>

					<label class="flex flex-col gap-1 text-caption text-muted-foreground">
						Thinking effort
						<select
							class={FIELD_CLASS}
							value={thinkingEffort}
							onchange={(event) => (thinkingEffort = event.currentTarget.value)}
						>
							{#each EFFORTS as effort (effort)}
								<option value={effort}>{effort || 'Per-tier / model default'}</option>
							{/each}
						</select>
					</label>

					<label class="flex flex-col gap-1 text-caption text-muted-foreground sm:col-span-2">
						API key (session-only)
						<Input
							type="password"
							bind:value={apiKey}
							placeholder={hasApiKey
								? 'Configured (session-only) — enter to replace'
								: 'Enter API key...'}
							autocomplete="new-password"
						/>
					</label>
				</div>

				{#if hasApiKey}
					<label class="flex items-center gap-2 text-caption text-muted-foreground">
						<input type="checkbox" class="size-3.5 accent-primary" bind:checked={clearKey} />
						Clear key
					</label>
				{/if}
			</section>

			<Separator />

			<section class="flex flex-col gap-2">
				<h3 class="text-body-sm font-semibold text-foreground">Intelligence Tiers</h3>
				<p class="text-caption text-muted-foreground">Role → tier</p>
				<div class="grid gap-2 sm:grid-cols-2">
					{#each ROLES as role (role)}
						<label class="flex items-center justify-between gap-2 text-caption text-muted-foreground">
							<span class="font-mono">{role}</span>
							<select
								class="h-control-sm w-32 rounded-md border border-border bg-background px-2 text-caption text-foreground"
								value={roleTiers[role] ?? 'balanced'}
								onchange={(event) => setRoleTier(role, event.currentTarget.value)}
							>
								{#each TIERS as tier (tier)}
									<option value={tier}>{tier}</option>
								{/each}
							</select>
						</label>
					{/each}
				</div>

				<Separator class="my-1" />

				<p class="text-caption text-muted-foreground">Tier → model override (blank uses main Model)</p>
				<div class="grid gap-2 sm:grid-cols-3">
					<label class="flex flex-col gap-1 text-caption text-muted-foreground">
						fast
						<Input bind:value={tierFast} placeholder={cfg?.tier_models?.fast ?? 'Use main model'} />
					</label>
					<label class="flex flex-col gap-1 text-caption text-muted-foreground">
						balanced
						<Input bind:value={tierBalanced} placeholder={cfg?.tier_models?.balanced ?? 'Use main model'} />
					</label>
					<label class="flex flex-col gap-1 text-caption text-muted-foreground">
						deep
						<Input bind:value={tierDeep} placeholder={cfg?.tier_models?.deep ?? 'Use main model'} />
					</label>
				</div>

				<p class="text-caption text-muted-foreground">Tier → effort override</p>
				<div class="grid gap-2 sm:grid-cols-3">
					{#each TIERS as tier (tier)}
						<label class="flex flex-col gap-1 text-caption text-muted-foreground">
							{tier}
							<select
								class={FIELD_CLASS}
								value={tierEfforts[tier] ?? ''}
								onchange={(event) => setTierEffort(tier, event.currentTarget.value)}
							>
								{#each EFFORTS as effort (effort)}
									<option value={effort}>{effort || tierEffortDefaultLabel(tier)}</option>
								{/each}
							</select>
						</label>
					{/each}
				</div>
			</section>

			<Separator />

			<section class="flex flex-col gap-2">
				<h3 class="text-body-sm font-semibold text-foreground">Run Controls</h3>

				<p class="text-caption text-muted-foreground">Roots</p>
				{#if roots.length > 0}
					<div class="flex flex-wrap gap-1">
						{#each roots as root (root)}
							<span class="inline-flex max-w-full items-center gap-1 rounded-full border border-border px-2 py-0.5 font-mono text-caption text-muted-foreground">
								<span class="truncate" title={root}>{root}</span>
								<button
									type="button"
									class="shrink-0 text-muted-foreground hover:text-foreground"
									aria-label={`Remove ${root}`}
									onclick={() => removeRoot(root)}
								>
									<X class="size-3" />
								</button>
							</span>
						{/each}
					</div>
				{/if}
				<div class="flex items-center gap-1.5">
					<Input
						bind:value={rootInput}
						placeholder="/path/to/project"
						onkeydown={(event) => {
							if (event.key === 'Enter') {
								event.preventDefault();
								addRoot();
							}
						}}
					/>
					<Button variant="outline" size="sm" disabled={!rootInput.trim()} onclick={addRoot}>Add</Button>
				</div>

				<div class="grid gap-1.5 sm:grid-cols-2">
					<label class="flex items-center justify-between gap-2 rounded-md border border-border px-2 py-1.5 text-caption text-foreground">
						<span>auto_rerun</span>
						<Switch checked={autoRerun} onCheckedChange={(value) => (autoRerun = Boolean(value))} />
					</label>
					<label class="flex items-center justify-between gap-2 rounded-md border border-border px-2 py-1.5 text-caption text-foreground">
						<span>llm_audit</span>
						<Switch checked={llmAudit} onCheckedChange={(value) => (llmAudit = Boolean(value))} />
					</label>
					<label class="flex items-center justify-between gap-2 rounded-md border border-border px-2 py-1.5 text-caption text-foreground">
						<span>enable_web_search</span>
						<Switch checked={webSearch} onCheckedChange={(value) => (webSearch = Boolean(value))} />
					</label>
					<label class="flex items-center justify-between gap-2 rounded-md border border-border px-2 py-1.5 text-caption text-foreground">
						<span>enable_friction_audit</span>
						<Switch checked={frictionAudit} onCheckedChange={(value) => (frictionAudit = Boolean(value))} />
					</label>
					<div class="flex items-center justify-between gap-2 rounded-md border border-border px-2 py-1.5 text-caption text-foreground sm:col-span-2">
						<div class="flex flex-col">
							<span>QA ↔ Implementation cycle limit</span>
							<span class="text-caption text-muted-foreground">
								{qaImplCapEnabled ? `Pause for approval after ${maxQaImplCycles} fix round(s)` : 'Unlimited (off)'}
							</span>
						</div>
						<div class="flex items-center gap-2">
							{#if qaImplCapEnabled}
								<input
									type="number"
									min="1"
									max="20"
									class="h-control-sm w-16 rounded-md border border-border bg-background px-2 text-center font-mono text-caption text-foreground"
									bind:value={maxQaImplCycles}
								/>
							{/if}
							<Switch
								checked={qaImplCapEnabled}
								onCheckedChange={(value) => (qaImplCapEnabled = Boolean(value))}
							/>
						</div>
					</div>
					<div class="flex items-center justify-between gap-2 rounded-md border border-border px-2 py-1.5 text-caption text-foreground sm:col-span-2">
						<div class="flex flex-col">
							<span>Max stage audit reruns</span>
							<span class="text-caption text-muted-foreground">0 = pause on first audit failure</span>
						</div>
						<input
							type="number"
							min="0"
							max="10"
							class="h-control-sm w-16 rounded-md border border-border bg-background px-2 text-center font-mono text-caption text-foreground"
							bind:value={maxReruns}
						/>
					</div>
				</div>

				<p class="mt-1 text-caption text-muted-foreground">
					Max tool calls per role (blank uses per-role default shown in placeholder)
				</p>
				<div class="grid gap-1.5 sm:grid-cols-3">
					{#each BUDGET_ROLES as role (role)}
						<label class="flex items-center justify-between gap-2 rounded-md border border-border px-2 py-1 text-caption text-foreground">
							<span class="font-mono">{role}</span>
							<input
								type="number"
								min="1"
								max="500"
								placeholder={String(cfg?.role_tool_budgets?.[role] ?? (role === 'orchestrator' ? 80 : 30))}
								class="h-control-sm w-16 rounded-md border border-border bg-background px-2 text-center font-mono text-caption text-foreground"
								value={roleToolBudgets[role] ?? ''}
								oninput={(event) => {
									roleToolBudgets = { ...roleToolBudgets, [role]: event.currentTarget.value };
								}}
							/>
						</label>
					{/each}
				</div>

				<label class="flex flex-col gap-1 text-caption text-muted-foreground">
					Gateway Base URL
					<Input bind:value={gateway} placeholder="same-origin (blank) or http://127.0.0.1:8090" />
				</label>
				<p class="text-caption text-muted-foreground">
					Stored locally in this browser; it routes the SSE stream and every gateway call.
				</p>
			</section>
		</DialogBody>

		<DialogFooter class="border-t border-border p-4">
			{#if saveNote}
				<span class="mr-auto text-caption text-[var(--fg-danger)]">{saveNote}</span>
			{:else if swarmStore.actionBusy}
				<span class="mr-auto text-caption text-muted-foreground">Working…</span>
			{:else}
				<Button
					variant="ghost"
					size="sm"
					class="mr-auto text-muted-foreground"
					onclick={() => {
						swarmStore.settingsOpen = false;
						swarmStore.appearanceSettingsOpen = true;
					}}
				>
					Appearance…
				</Button>
			{/if}
			<Button
				variant="outline"
				size="sm"
				disabled={saving}
				onclick={() => (swarmStore.settingsOpen = false)}
			>
				Cancel
			</Button>
			<Button size="sm" disabled={saving || swarmStore.actionBusy} onclick={() => void save()}>
				<Save class="size-3.5" />
				{saving ? 'Saving…' : 'Save'}
			</Button>
		</DialogFooter>
	</DialogContent>
</Dialog>
