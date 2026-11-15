# partsctl

Warehouse CLI for the maintenance team. It talks to the internal **parts service**
(`PARTS_URL`, API key in `PARTS_API_KEY`; both read from `.env` or the environment).

```sh
python -m partsctl health                    # service health
python -m partsctl list                      # the first page of parts
python -m partsctl show prt_0001             # one part: supplier, stock, bins, price
python -m partsctl show prt_0004
python -m partsctl add --sku BRG-6206-2RS --name "Deep groove ball bearing 6206" \
    --supplier sup_017 --price 4.95          # register a new part
```

`list` shows one page at a time (`--page`, `--per-page`). `show` exits 3 when the part does
not exist.

`python -m unittest discover -s tests` runs the unit tests (no network).
