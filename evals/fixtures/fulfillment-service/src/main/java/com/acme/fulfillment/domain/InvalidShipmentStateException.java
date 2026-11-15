package com.acme.fulfillment.domain;

public class InvalidShipmentStateException extends RuntimeException {
    public InvalidShipmentStateException(String id, ShipmentStatus status, String action) {
        super("Shipment " + id + " is " + status + " and cannot " + action);
    }
}
