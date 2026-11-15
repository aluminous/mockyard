package com.acme.fulfillment.api;

import com.acme.fulfillment.api.dto.CreateShipmentRequest;
import com.acme.fulfillment.api.dto.PageResponse;
import com.acme.fulfillment.api.dto.ShipmentResponse;
import com.acme.fulfillment.domain.Shipment;
import com.acme.fulfillment.service.ShipmentService;
import jakarta.validation.Valid;
import java.net.URI;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

@RestController
@RequestMapping("/api/v1/shipments")
public class ShipmentController {
    private final ShipmentService service;

    public ShipmentController(ShipmentService service) {
        this.service = service;
    }

    @PostMapping
    public ResponseEntity<ShipmentResponse> create(@Valid @RequestBody CreateShipmentRequest request) {
        var a = request.address();
        Shipment shipment = service.create(
                request.orderId(),
                request.items().stream().map(i -> new Shipment.Line(i.sku(), i.quantity())).toList(),
                new Shipment.Destination(a.name(), a.street(), a.city(), a.postalCode(), a.country()));
        return ResponseEntity.created(URI.create("/api/v1/shipments/" + shipment.id()))
                .body(ShipmentResponse.from(shipment));
    }

    @GetMapping("/{id}")
    public ShipmentResponse get(@PathVariable String id) {
        return ShipmentResponse.from(service.get(id));
    }

    @GetMapping
    public PageResponse<ShipmentResponse> list(
            @RequestParam String orderId,
            @RequestParam(defaultValue = "0") int page,
            @RequestParam(defaultValue = "20") int size) {
        var all = service.forOrder(orderId).stream().map(ShipmentResponse::from).toList();
        return PageResponse.of(all, page, size);
    }

    @PostMapping("/{id}/cancel")
    public ShipmentResponse cancel(@PathVariable String id) {
        return ShipmentResponse.from(service.cancel(id));
    }
}
