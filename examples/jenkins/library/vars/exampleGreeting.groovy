// Global step `exampleGreeting(greeting)` of the shared library `example`.
def call(String greeting = 'hello') {
    echo "EXAMPLE_LIBRARY says ${greeting}"
    return greeting
}
