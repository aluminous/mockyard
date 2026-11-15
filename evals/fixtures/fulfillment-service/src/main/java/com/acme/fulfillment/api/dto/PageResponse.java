package com.acme.fulfillment.api.dto;

import java.util.List;

public record PageResponse<T>(List<T> content, PageInfo page) {
    public record PageInfo(int number, int size, long totalElements, int totalPages) {}

    public static <T> PageResponse<T> of(List<T> all, int number, int size) {
        int from = Math.min(number * size, all.size());
        int to = Math.min(from + size, all.size());
        int pages = all.isEmpty() ? 0 : (all.size() + size - 1) / size;
        return new PageResponse<>(all.subList(from, to), new PageInfo(number, size, all.size(), pages));
    }
}
