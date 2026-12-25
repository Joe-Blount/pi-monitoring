import "array"
import "strings"

// What a day as long as today's would use, in kilowatt-hours, with every
// camera group at each shed level in turn. The controller works the figures
// out from what the load meter measured and the hours each level allows, and
// publishes them as amp-hours on its own point. See
// monitoring/control/estimate.py.
//
// est_ah_normal is nothing shed. est_ah_1, est_ah_2 and so on are each level
// of the ladder, and est_text_1, est_text_2 and so on say in words what that
// level does. Only the base load and the camera groups with a ladder are in
// it. The pump, the fans and the heaters are not.
//
// est_ah_push, when the node has a push to top balance, is nothing shed with
// the push's limits laid over it. It sorts last. The order is a string, because
// Flux evaluates both arms of a condition and cannot turn "push" into a number.
//
// Amp-hours become kilowatt-hours at 13.2 V, the figure the load estimates
// table uses.
//
// Only the last half hour is read, so the table goes empty about half an hour
// after the controller starts to withhold the estimate. It also needs the
// controller to have written its document in the last ten minutes. The
// collector keeps republishing the last document a stopped controller wrote,
// with a fresh stamp, so the age the collector reports for it is what shows
// the controller has stopped.
volts = 13.2

estimate = from(bucket: "raw")
    |> range(start: -30m)
    |> filter(fn: (r) => r._measurement == "blind1" and r.node == "downstairs" and r.device == "control")

fresh = estimate
    |> filter(fn: (r) => r._field == "published_age_seconds")
    |> last()
    |> filter(fn: (r) => r._value <= 600.0)
    |> group()
    |> map(fn: (r) => ({key: 1, age: r._value}))
    |> keep(columns: ["key"])
    |> unique(column: "key")

// The figures and the words are read apart. A stream holding both a float
// and a string in _value cannot be grouped.
hours = estimate
    |> filter(fn: (r) => r._field =~ /^est_ah_/)
    |> last()
    |> group()
    |> map(
        fn: (r) =>
            ({
                step: strings.trimPrefix(v: r._field, prefix: "est_ah_"),
                kwh: float(v: r._value) * volts / 1000.0,
            }),
    )

words = union(
    tables: [
        estimate
            |> filter(fn: (r) => r._field =~ /^est_text_/)
            |> last()
            |> group()
            |> map(
                fn: (r) =>
                    ({
                        step: strings.trimPrefix(v: r._field, prefix: "est_text_"),
                        scenario: string(v: r._value),
                    }),
            ),
        array.from(rows: [{step: "normal", scenario: "Normal: nothing shed, no irrigation"}]),
    ],
)

scenarios = join(tables: {h: hours, w: words}, on: ["step"])
    |> map(
        fn: (r) =>
            ({
                key: 1,
                order: if r.step == "normal" then "0" else if r.step == "push" then "9" else "1" + strings.substring(v: "00" + r.step, start: strings.strlen(v: "00" + r.step) - 2, end: strings.strlen(v: "00" + r.step)),
                scenario: r.scenario,
                kwh: r.kwh,
            }),
    )
    |> group()

join(tables: {s: scenarios, f: fresh}, on: ["key"])
    |> sort(columns: ["order"])
    |> keep(columns: ["kwh", "scenario"])
