package com.acme.fulfillment.domain;

public class ShipmentNotFoundException extends RuntimeException {
    public ShipmentNotFoundException(String id) {
        super("Shipment " + id + " not found");
    }
}
