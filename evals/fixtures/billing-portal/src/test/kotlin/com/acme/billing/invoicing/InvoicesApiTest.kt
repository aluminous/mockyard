package com.acme.billing.invoicing

import com.acme.billing.config.InvoicingConfig
import com.acme.billing.invoicing.generated.model.CreateInvoiceLine
import com.acme.billing.invoicing.generated.model.Currency
import com.acme.billing.invoicing.generated.model.InvoiceStatus
import com.acme.billing.portal.InvoicePages
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer

/** Response bodies are the finance team's recordings from their staging service. */
class InvoicesApiTest {

    private fun fixture(name: String): String =
        requireNotNull(javaClass.getResource("/fixtures/$name")) { "missing fixture $name" }.readText()

    private fun json(name: String, code: Int = 200) = MockResponse()
        .setResponseCode(code)
        .setHeader("Content-Type", if (code >= 400) "application/problem+json" else "application/json")
        .setBody(fixture(name))

    private fun pages(server: MockWebServer, pageSize: Int = 2) = InvoicePages(
        InvoicingGateway.create(InvoicingConfig(server.url("/").toString(), token = "test-token")), pageSize,
    )

    @Test
    fun `open invoices page through with the cursor`() = MockWebServer().use { server ->
        server.enqueue(json("invoices-open-page-1.json"))
        server.enqueue(json("invoices-open-page-2.json"))
        val pages = pages(server)

        val first = pages.openInvoices()
        assertEquals(listOf("inv_7Hq2Lm", "inv_b2Fx9p"), first.rows.map { it.id })
        assertEquals("EUR 2670.00", first.rows[0].due)
        assertEquals("YWZ0ZXI6aW52X2IyRng5cA", first.nextCursor)
        val firstRequest = server.takeRequest()
        assertEquals("/v3/invoices?status=OPEN&limit=2", firstRequest.path)
        assertEquals("Bearer test-token", firstRequest.getHeader("Authorization"))

        val second = pages.openInvoices(first.nextCursor)
        assertEquals(listOf("inv_Rk4sWz", "inv_Ue8yJd"), second.rows.map { it.id })
        assertEquals("EUR 658.00", second.rows[0].due)   // partly paid: 858.00 total
        assertEquals("USD 1990.00", second.rows[1].due)
        assertNull(second.nextCursor)
        assertEquals("/v3/invoices?status=OPEN&limit=2&cursor=YWZ0ZXI6aW52X2IyRng5cA", server.takeRequest().path)
    }

    @Test
    fun `invoice detail`() = MockWebServer().use { server ->
        server.enqueue(json("invoice-inv_7Hq2Lm.json"))
        val invoice = pages(server).detail("inv_7Hq2Lm")!!
        assertEquals("INV-2026-0091", invoice.number)
        assertEquals(InvoiceStatus.OPEN, invoice.status)
        assertEquals(267000, invoice.total.amountMinor)
        assertEquals("2026-10-01T08:00:00Z", invoice.issuedAt)
        assertEquals(listOf(1, 12), invoice.lines.map { it.quantity })
        assertEquals("/v3/invoices/inv_7Hq2Lm", server.takeRequest().path)
    }

    @Test
    fun `unknown invoice is the not-found page`() = MockWebServer().use { server ->
        server.enqueue(json("problem-invoice-not-found.json", 404))
        assertNull(pages(server).detail("inv_0000000"))
        assertEquals("/v3/invoices/inv_0000000", server.takeRequest().path)
    }

    @Test
    fun `a quote becomes a draft invoice`() = MockWebServer().use { server ->
        server.enqueue(json("invoice-created.json", 201))
        val invoice = pages(server).draftFromQuote(
            "cus_N4kT8a", Currency.EUR,
            listOf(CreateInvoiceLine("Onboarding package", 1, 120000), CreateInvoiceLine("Additional seats", 5, 1500)),
            dueDate = "2026-12-15",
        )
        assertEquals(InvoiceStatus.DRAFT, invoice.status)
        assertEquals("inv_jMy14N", invoice.id)
        assertEquals("INV-2026-0102", invoice.number)
        assertEquals(127500, invoice.total.amountMinor)   // 1 x 1200.00 + 5 x 15.00
        assertNull(invoice.issuedAt)
        val request = server.takeRequest()
        assertEquals("POST", request.method)
        assertEquals("/v3/invoices", request.path)
        assertEquals(
            """{"customer_id":"cus_N4kT8a","currency":"EUR","lines":[{"description":"Onboarding package","quantity":1,"unit_amount_minor":120000},{"description":"Additional seats","quantity":5,"unit_amount_minor":1500}],"due_date":"2026-12-15"}""",
            request.body.readUtf8(),
        )
    }
}
