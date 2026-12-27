<script setup>
import { computed, ref, watch } from 'vue'
import { Button, Dialog } from 'frappe-ui'
import { closeOldRequests, getOldRequests } from '@/data/api'

/**
 * Clear requests from before a date, once.
 *
 * After a stock count the old ones mean nothing, but they stay on the item
 * cards as "Request sent" and stop people asking again. The date is chosen and
 * the count shown before anything is touched, because cancelling cannot be
 * undone. The server works in batches, so this can say how far it has got.
 */
const props = defineProps({
	modelValue: { type: Boolean, default: false },
})
const emit = defineEmits(['update:modelValue', 'cleared'])

const upto = ref('')
const found = ref(null)
const checking = ref(false)
const running = ref(false)
const result = ref(null)
const error = ref('')

/** The local calendar date; `toISOString` would give yesterday's before 3am. */
function dateString(daysAgo = 0) {
	const d = new Date()
	d.setDate(d.getDate() - daysAgo)
	const pad = (n) => String(n).padStart(2, '0')
	return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

watch(
	() => props.modelValue,
	(open) => {
		if (!open) return
		result.value = null
		error.value = ''
		const yesterday = dateString(1)
		if (upto.value === yesterday) check()
		else upto.value = yesterday
	},
)
watch(upto, check)

let seq = 0
async function check() {
	const mine = ++seq
	found.value = null
	result.value = null
	error.value = ''
	if (!upto.value) return
	checking.value = true
	try {
		const res = await getOldRequests(upto.value)
		if (mine === seq) found.value = res
	} catch (e) {
		if (mine === seq) error.value = e.message || 'Could not count the requests'
	} finally {
		if (mine === seq) checking.value = false
	}
}

const types = computed(() =>
	Object.entries(found.value?.types || {})
		.map(([type, count]) => `${type}: ${count}`)
		.join(' · '),
)
const handled = computed(() => {
	const r = result.value
	return r ? r.cancelled + r.stopped + r.failed.length : 0
})

async function run() {
	running.value = true
	error.value = ''
	result.value = { cancelled: 0, stopped: 0, failed: [], done: false }
	let after = null
	try {
		for (;;) {
			const res = await closeOldRequests({ upto: upto.value, after })
			result.value.cancelled += res.cancelled
			result.value.stopped += res.stopped
			result.value.failed.push(...res.failed)
			after = res.after
			if (res.done) break
		}
		result.value.done = true
	} catch (e) {
		// What was closed stays closed; running it again carries on with the rest.
		error.value = `${e.message || 'It stopped before the end'}. Press Clear again to carry on.`
	} finally {
		running.value = false
		emit('cleared')
	}
}

function close(open) {
	// Closing half way would hide a job that is still working.
	if (!open && running.value) return
	emit('update:modelValue', open)
}
</script>

<template>
	<Dialog :model-value="modelValue" :options="{ size: 'md' }" @update:model-value="close">
		<template #body>
			<div class="flex flex-col gap-4 p-5">
				<div>
					<h2 class="text-lg font-semibold text-ink-gray-9">Clear old requests</h2>
					<p class="text-p-sm text-ink-gray-5">
						For after a stock count. Old requests stop showing as "Request sent" on the items. No stock
						is moved.
					</p>
				</div>

				<label class="flex flex-col gap-1 text-p-sm text-ink-gray-7">
					Everything dated up to and including
					<input
						v-model="upto"
						type="date"
						:max="dateString()"
						:disabled="running"
						class="h-10 rounded-lg border border-outline-gray-2 bg-surface-white px-3 text-base text-ink-gray-9 focus:border-outline-gray-4 focus:outline-none"
					/>
				</label>

				<div v-if="result" class="rounded-lg bg-surface-gray-2 px-3 py-2 text-p-sm text-ink-gray-8">
					<p class="font-medium">
						{{ result.done ? 'Done' : running ? `Clearing… ${handled} of ${found?.total ?? ''}` : 'Stopped' }}
					</p>
					<p>{{ result.cancelled }} cancelled, {{ result.stopped }} closed.</p>
					<template v-if="result.failed.length">
						<p class="mt-1 text-ink-red-3">{{ result.failed.length }} could not be cleared:</p>
						<ul class="max-h-32 overflow-y-auto text-p-xs">
							<li v-for="f in result.failed" :key="f.name">{{ f.name }}: {{ f.reason }}</li>
						</ul>
					</template>
				</div>
				<p v-else-if="checking" class="text-p-sm text-ink-gray-5">Counting…</p>
				<div v-else-if="found" class="rounded-lg bg-surface-gray-2 px-3 py-2 text-p-sm text-ink-gray-8">
					<p v-if="!found.total">No open requests up to that date.</p>
					<template v-else>
						<p><b>{{ found.cancel }}</b> with nothing moved yet will be cancelled.</p>
						<p><b>{{ found.stop }}</b> partly moved will be closed. What arrived stays; the rest is no longer expected.</p>
						<p class="mt-1 text-p-xs text-ink-gray-5">{{ types }}</p>
					</template>
					<p v-if="found.drafts" class="mt-1 text-p-xs text-ink-gray-5">
						{{ found.drafts }} drafts are left as they are. They do not show on the items.
					</p>
				</div>

				<p v-if="error" class="text-p-sm text-ink-red-3">{{ error }}</p>

				<div class="flex justify-end gap-2">
					<Button :label="result?.done ? 'Close' : 'Back'" :disabled="running" @click="close(false)" />
					<Button
						v-if="!result?.done && found?.total"
						theme="red"
						variant="solid"
						:label="`Clear ${found.total} requests`"
						:loading="running"
						@click="run"
					/>
				</div>
			</div>
		</template>
	</Dialog>
</template>
