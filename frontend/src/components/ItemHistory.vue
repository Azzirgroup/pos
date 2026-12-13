<script setup>
import { computed, ref, watch } from 'vue'
import { Button, Dialog, FormControl, Spinner } from 'frappe-ui'
import DataTable from '@/components/DataTable.vue'
import DocumentModal from '@/components/DocumentModal.vue'
import { getItemHistory } from '@/data/api'
import { fmtMoney } from '@/utils/format'
import LucideChevronLeft from '~icons/lucide/chevron-left'

/**
 * Who bought what.
 *
 * The customer list answers "what does this person owe". This answers the
 * question actually asked across the counter: *this* tub is moving — who is
 * buying it, and would they take another? Sales shows documents and Inventory
 * shows counts; neither joins a product to the people who carried it out.
 *
 * Three levels, because that is how the question gets asked:
 *
 *   items  →  who bought it  →  the individual sales
 *
 * Opened with a `customer` the whole thing narrows to one person's shopping,
 * and the middle level collapses — "who bought it" has one answer already —
 * so an item goes straight to their sales of it.
 */
const props = defineProps({
	open: { type: Boolean, default: false },
	/** Fixes the history to one person. Null shows the whole shop. */
	customer: { type: String, default: null },
	customerName: { type: String, default: null },
})

const emit = defineEmits(['update:open', 'notify'])

const data = ref(null)
const loading = ref(false)
const days = ref(90)
const search = ref('')

/** Where the drill-down currently is. */
const item = ref(null)
const itemName = ref(null)
const buyer = ref(null)
const buyerName = ref(null)

const PERIODS = [
	{ label: 'Last 30 days', value: 30 },
	{ label: 'Last 90 days', value: 90 },
	{ label: 'Last year', value: 365 },
	{ label: 'Everything', value: 0 },
]

/** The person in play: the one drilled into, or the one we were opened for. */
const activeCustomer = computed(() => buyer.value || props.customer)

/** Whoever is in play, named — drilled into, or handed in when we were opened. */
const activeName = computed(
	() => buyerName.value || props.customerName || props.customer || null,
)

const title = computed(() => {
	if (item.value && activeCustomer.value) return `${itemName.value} · ${activeName.value}`
	if (item.value) return `${itemName.value} · who bought it`
	if (props.customer) return `${props.customerName || props.customer} · items bought`
	return 'Item history'
})

watch(
	() => [props.open, props.customer],
	([open]) => {
		if (!open) return
		// A fresh open starts at the top. Keeping the previous drill-down would
		// show one customer's history under another customer's name.
		item.value = null
		itemName.value = null
		buyer.value = null
		buyerName.value = null
		search.value = ''
		load()
	},
	{ immediate: true },
)

watch([days, item, buyer], () => {
	if (props.open) load()
})

/** Debounced so the list does not refetch on every keystroke. */
let typing = null
watch(search, () => {
	if (!props.open || item.value) return
	clearTimeout(typing)
	typing = setTimeout(load, 300)
})

async function load() {
	loading.value = true
	try {
		data.value = await getItemHistory({
			days: days.value,
			item: item.value,
			customer: activeCustomer.value,
			search: search.value,
		})
	} catch (e) {
		emit('notify', { message: e.message || 'Could not load the history', tone: 'bad' })
	} finally {
		loading.value = false
	}
}

function drill(row) {
	if (data.value?.level === 'items') {
		item.value = row.item_code
		itemName.value = row.item_name
		return
	}
	if (data.value?.level === 'buyers') {
		buyer.value = row.customer
		buyerName.value = row.customer_name
		return
	}
	// 'sales' — the row is a document, so open it.
	openDoc(row)
}

function back() {
	// Walk out the way we came in. With a fixed customer there is no buyers
	// level to return to, so an item steps straight back to the list.
	if (buyer.value) {
		buyer.value = null
		buyerName.value = null
		return
	}
	item.value = null
	itemName.value = null
}

const canGoBack = computed(() => Boolean(item.value || buyer.value))

const docOpen = ref(false)
const docKey = ref(null)
const docName = ref(null)

function openDoc(row) {
	if (!row?.doc_key || !row?.voucher_no) return
	docKey.value = row.doc_key
	docName.value = row.voucher_no
	docOpen.value = true
}

const EMPTY = {
	items: 'Nothing sold in this period.',
	buyers: 'Nobody bought this in this period.',
	sales: 'No sales of this item to this customer in this period.',
}
</script>

<template>
	<Dialog
		:model-value="open"
		:options="{ title, size: '4xl' }"
		@update:model-value="emit('update:open', $event)"
	>
		<template #body-content>
			<div class="flex flex-col gap-3">
				<div class="flex flex-wrap items-center gap-2">
					<Button
						v-if="canGoBack"
						variant="subtle"
						:icon-left="LucideChevronLeft"
						label="Back"
						@click="back"
					/>
					<!-- Search belongs to the item list only: once an item is picked
					     the rows are people, and a box labelled for items would
					     filter nothing anyone expects. -->
					<div v-if="!item" class="w-[240px]">
						<FormControl v-model="search" type="text" placeholder="Search items…" />
					</div>

					<!-- What the figures below add up to, said once rather than
					     left to be counted down the column. -->
					<div v-if="data?.totals" class="flex flex-wrap items-center gap-2">
						<div class="rounded-lg bg-surface-gray-2 px-2.5 py-1.5">
							<span class="text-p-xs text-ink-gray-5">
								{{ data.level === 'items' ? 'Items' : 'Buyers' }}
							</span>
							<span class="tabular ml-1.5 text-p-sm font-semibold text-ink-gray-9">
								{{ (data.totals.items ?? data.totals.buyers ?? 0).toLocaleString() }}
							</span>
						</div>
						<div class="rounded-lg bg-surface-gray-2 px-2.5 py-1.5">
							<span class="text-p-xs text-ink-gray-5">Qty</span>
							<span class="tabular ml-1.5 text-p-sm font-semibold text-ink-gray-9">
								{{ Number(data.totals.qty || 0).toLocaleString() }}
							</span>
						</div>
						<div class="rounded-lg bg-surface-gray-2 px-2.5 py-1.5">
							<span class="text-p-xs text-ink-gray-5">Value</span>
							<span class="tabular ml-1.5 text-p-sm font-semibold text-ink-gray-9">
								{{ fmtMoney(data.totals.value || 0) }}
							</span>
						</div>
					</div>

					<div class="ml-auto w-[170px]">
						<FormControl type="select" v-model="days" :options="PERIODS" />
					</div>
				</div>

				<div v-if="loading && !data" class="grid h-40 place-items-center">
					<Spinner class="h-5 w-5" />
				</div>

				<div v-else-if="data" class="max-h-[55vh] overflow-auto rounded-lg border border-outline-gray-2">
					<DataTable
						:columns="data.columns"
						:rows="data.rows"
						:loading="loading"
						:empty-text="EMPTY[data.level]"
						row-link
						@row-click="drill"
					>
						<!-- `row-link` makes the first column the way in, which at this
						     level is the date. The document number is what anyone
						     actually reaches for, so it opens the document too. -->
						<template #cell-voucher_no="{ row, value }">
							<button
								v-if="row.doc_key"
								class="text-left font-medium text-ink-blue-3 hover:text-ink-blue-4 hover:underline"
								:title="`Open ${value}`"
								@click.stop="openDoc(row)"
							>
								{{ value }}
							</button>
							<span v-else class="text-ink-gray-7">{{ value || '—' }}</span>
						</template>
					</DataTable>
				</div>
			</div>
		</template>
	</Dialog>

	<DocumentModal v-model:open="docOpen" :doc-key="docKey" :name="docName" />
</template>
