package com.acme.billing.portal

import com.acme.billing.invoicing.InvoicingGateway
import com.acme.billing.invoicing.generated.model.CreateInvoiceLine
import com.acme.billing.invoicing.generated.model.Currency
import com.acme.billing.invoicing.generated.model.Invoice
import com.acme.billing.invoicing.generated.model.InvoiceStatus
import com.acme.billing.invoicing.generated.model.Money

data class InvoiceRow(val id: String, val number: String, val due: String, val dueDate: String?, val overdue: Boolean)

data class OpenInvoicesPage(val rows: List<InvoiceRow>, val nextCursor: String?)

/** The portal pages backed by the invoicing API. */
class InvoicePages(private val gateway: InvoicingGateway, private val pageSize: Int) {

    /** "Open invoices": one page at a time; the UI's "more" button passes `nextCursor` back. */
    fun openInvoices(cursor: String? = null): OpenInvoicesPage {
        val page = gateway.page(InvoiceStatus.OPEN, pageSize, cursor)
        val rows = page.items.map { InvoiceRow(it.id, it.number, format(it.amountDue), it.dueDate, it.status == InvoiceStatus.OVERDUE) }
        return OpenInvoicesPage(rows, if (page.hasMore) page.nextCursor else null)
    }

    /** The detail page, or null for the "invoice not found" page. */
    fun detail(id: String): Invoice? = gateway.invoice(id)

    /** Sales turns an accepted quote into a draft invoice; finance issues it later. */
    fun draftFromQuote(customerId: String, currency: Currency, lines: List<CreateInvoiceLine>, dueDate: String?): Invoice {
        val invoice = gateway.draft(customerId, currency, lines, dueDate)
        check(invoice.status == InvoiceStatus.DRAFT) { "invoicing created ${invoice.id} as ${invoice.status}" }
        return invoice
    }

    companion object {
        fun format(m: Money): String {
            val major = m.amountMinor / 100
            val minor = (m.amountMinor % 100).toString().padStart(2, '0')
            return "${m.currency.value} $major.$minor"
        }
    }
}
