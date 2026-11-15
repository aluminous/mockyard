package com.acme.shipping.checkout

import com.acme.shipping.fulfillment.FulfillmentGateway
import com.acme.shipping.fulfillment.ShipmentNotCancellableException
import com.acme.shipping.fulfillment.generated.model.AddressDto
import com.acme.shipping.fulfillment.generated.model.ShipmentResponse

data class PaidOrder(val id: String, val lines: List<Pair<String, Int>>, val address: AddressDto)

sealed interface CancelOutcome {
    data class Cancelled(val shipment: ShipmentResponse) : CancelOutcome
    data class StartReturn(val reason: String) : CancelOutcome
}

class ShipmentService(private val fulfillment: FulfillmentGateway) {

    /** Flow 1: an order was paid. */
    fun onOrderPaid(order: PaidOrder): ShipmentResponse =
        fulfillment.requestShipment(order.id, order.lines, order.address)

    /** Flow 2: the order page shows the shipment status ("unknown" if the service lost it). */
    fun statusLine(shipmentId: String): String =
        fulfillment.shipment(shipmentId)?.let { "${it.status} (${it.carrier ?: "no carrier yet"})" } ?: "unknown"

    /** Flow 3: customer service cancels. */
    fun cancel(shipmentId: String): CancelOutcome = try {
        CancelOutcome.Cancelled(fulfillment.cancel(shipmentId))
    } catch (e: ShipmentNotCancellableException) {
        CancelOutcome.StartReturn(e.message ?: "not cancellable")
    }

    /** Flow 4: all shipments of an order (split shipments). */
    fun shipmentsOf(orderId: String): List<ShipmentResponse> = fulfillment.shipmentsForOrder(orderId)
}
