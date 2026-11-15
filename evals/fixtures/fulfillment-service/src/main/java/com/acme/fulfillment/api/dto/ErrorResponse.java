package com.acme.fulfillment.api.dto;

import java.util.List;

/** `fields` is only present for validation errors (non_null inclusion). */
public record ErrorResponse(String code, String message, List<FieldError> fields) {
    public record FieldError(String field, String message) {}

    public static ErrorResponse of(String code, String message) {
        return new ErrorResponse(code, message, null);
    }
}
