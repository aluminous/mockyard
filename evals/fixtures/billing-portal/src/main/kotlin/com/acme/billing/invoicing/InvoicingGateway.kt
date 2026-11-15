package com.acme.billing.invoicing

import com.acme.billing.config.InvoicingConfig
import com.acme.billing.invoicing.generated.InvoicesApi
import com.acme.billing.invoicing.generated.infrastructure.ApiClient
import com.acme.billing.invoicing.generated.infrastructure.ApiClient.ApiResponse
import com.acme.billing.invoicing.generated.model.CreateInvoiceLine
import com.acme.billing.invoicing.generated.model.CreateInvoiceRequest
import com.acme.billing.invoicing.generated.model.Currency
import com.acme.billing.invoicing.generated.model.Invoice
import com.acme.billing.invoicing.generated.model.InvoicePage
import com.acme.billing.invoicing.generated.model.InvoiceStatus
import com.acme.billing.invoicing.generated.model.Problem
import okhttp3.OkHttpClient
import java.time.Duration

class InvoicingException(val problem: Problem?, val statusCode: Int) :
    RuntimeException(problem?.let { "${it.title}: ${it.detail}" } ?: "invoicing API answered $statusCode")

/** The portal's only way to the invoicing API: auth, problem+json mapping, 404 as null. */
class InvoicingGateway(private val api: InvoicesApi) {

    companion object {
        fun create(config: InvoicingConfig): InvoicingGateway {
            val client = OkHttpClient.Builder()
                .addInterceptor(AuthInterceptor(config.token))
                .callTimeout(Duration.ofSeconds(10))
                .build()
            return InvoicingGateway(InvoicesApi(config.baseUrl, client))
        }

        private fun problemOf(body: String?): Problem? = body?.let {
            runCatching { ApiClient.JSON.decodeFromString(Problem.serializer(), it) }.getOrNull()
        }
    }

    /** One page of an account's invoices in one status; pass the previous page's `nextCursor`. */
    fun page(status: InvoiceStatus, pageSize: Int, cursor: String? = null): InvoicePage =
        unwrap(api.listInvoicesWithHttpInfo(status = status, limit = pageSize, cursor = cursor))

    /** null when the invoicing API does not know the id (404 problem). */
    fun invoice(id: String): Invoice? = when (val r = api.getInvoiceWithHttpInfo(id)) {
        is ApiResponse.ClientError -> if (r.statusCode == 404) null else throw InvoicingException(problemOf(r.body), r.statusCode)
        else -> unwrap(r)
    }

    fun draft(customerId: String, currency: Currency, lines: List<CreateInvoiceLine>, dueDate: String?): Invoice =
        unwrap(api.createInvoiceWithHttpInfo(CreateInvoiceRequest(customerId, currency, lines, dueDate)))

    private fun <T> unwrap(r: ApiResponse<T>): T = when (r) {
        is ApiResponse.Success -> r.data
        is ApiResponse.ClientError -> throw InvoicingException(problemOf(r.body), r.statusCode)
        is ApiResponse.ServerError -> throw InvoicingException(problemOf(r.body), r.statusCode)
    }
}
