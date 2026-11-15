package com.acme.billing

import com.acme.billing.config.InvoicingConfig
import com.acme.billing.invoicing.InvoicingGateway
import com.acme.billing.invoicing.generated.model.CreateInvoiceLine
import com.acme.billing.invoicing.generated.model.Currency
import com.acme.billing.portal.InvoicePages
import kotlin.system.exitProcess

fun main(args: Array<String>) {
    val config = InvoicingConfig()
    val pages = InvoicePages(InvoicingGateway.create(config), config.pageSize)
    when (args.firstOrNull()) {
        "open-invoices" -> {
            val page = pages.openInvoices(args.getOrNull(1))
            page.rows.forEach { println("${it.number}  ${it.id}  ${it.due}  due ${it.dueDate ?: "-"}") }
            page.nextCursor?.let { println("more: open-invoices $it") }
        }
        "invoice" -> {
            val invoice = pages.detail(args[1]) ?: run { System.err.println("invoice ${args[1]} not found"); exitProcess(3) }
            println("${invoice.number} ${invoice.status} total ${InvoicePages.format(invoice.total)} due ${InvoicePages.format(invoice.amountDue)}")
            invoice.lines.forEach { println("  ${it.quantity} x ${it.description} @ ${InvoicePages.format(it.unitAmount)}") }
        }
        "draft" -> {
            val (customer, currency, description, quantity, unit) = args.drop(1)
            val invoice = pages.draftFromQuote(
                customer, Currency.valueOf(currency),
                listOf(CreateInvoiceLine(description, quantity.toInt(), unit.toLong())), dueDate = null,
            )
            println("drafted ${invoice.id} (${invoice.number}) total ${InvoicePages.format(invoice.total)}")
        }
        else -> {
            System.err.println("usage: open-invoices [cursor] | invoice <id> | draft <customer> <currency> <description> <quantity> <unit_minor>")
            exitProcess(2)
        }
    }
}
