import Toybox.Application;
import Toybox.Communications;
import Toybox.Graphics;
import Toybox.Lang;
import Toybox.System;
import Toybox.Time;
import Toybox.Timer;
import Toybox.WatchUi;

class VegaApp extends Application.AppBase {
    function initialize() {
        AppBase.initialize();
    }

    function getInitialView() as [WatchUi.Views] or [WatchUi.Views, WatchUi.InputDelegates] {
        var view = new VegaView();
        return [view, new VegaButtons(view)];
    }
}

class VegaView extends WatchUi.View {
    private var timer = new Timer.Timer();
    private var counter = 0;
    private var pending as String? = null;
    private var pendingAnswer = false;
    private var state = "loading";
    private var question as String? = null;
    private var card as String? = null;
    private var options as Array<String> = [];
    private var choice = -1;
    private var remainingChecks = 6;

    function initialize() {
        View.initialize();
    }

    function onShow() as Void {
        Communications.registerForPhoneAppMessages(method(:received));
        send(false);
    }

    function onHide() as Void {
        timer.stop();
        pending = null;
        Communications.registerForPhoneAppMessages(null);
    }

    function send(answer as Boolean) as Void {
        timer.stop();
        counter += 1;
        var id = Time.now().value().toString() + "-" + System.getTimer().toString() + "-" + counter.toString();
        pending = id;
        pendingAnswer = answer;
        state = answer ? "sending" : "loading";
        var message = {"v" => 1, "id" => id, "type" => answer ? "answer" : "sync"} as Dictionary;
        if (answer) {
            message["card"] = card;
            message["choice"] = choice;
        }
        timer.start(method(:timedOut), 15000, false);
        Communications.transmit(message, null, new VegaTransmitListener(method(:deliveryFailed), id));
        WatchUi.requestUpdate();
    }

    function timedOut() as Void {
        var id = pending;
        if (id != null) {
            deliveryFailed(id);
        }
    }

    function deliveryFailed(id as String) as Void {
        if (pending != null && id.equals(pending)) {
            timer.stop();
            pending = null;
            state = pendingAnswer ? "unconfirmed" : "no_phone";
            WatchUi.requestUpdate();
        }
    }

    function received(message as Communications.PhoneAppMessage) as Void {
        var data = message.data;
        if (!(data instanceof Dictionary) || pending == null || data["v"] != 1
            || !(data["id"] instanceof String) || !data["id"].equals(pending)) {
            return;
        }
        var result = data["state"];
        if (!(result instanceof String)) {
            return;
        }
        timer.stop();
        pending = null;
        state = result;
        if (pendingAnswer) {
            if (result.equals("accepted")) {
                clearCard();
                timer.start(method(:checkAgain), 1800, false);
            } else if (result.equals("busy")) {
                state = "unconfirmed";
            } else if (!result.equals("unconfirmed")) {
                clearCard();
            }
        } else if (result.equals("question")) {
            clearCard();
            if (!loadCard(data)) {
                state = "needs_phone";
            }
        } else {
            clearCard();
            if (result.equals("working") && remainingChecks > 0) {
                remainingChecks -= 1;
                timer.start(method(:checkAgain), 6000, false);
            }
        }
        WatchUi.requestUpdate();
    }

    private function clearCard() as Void {
        question = null;
        card = null;
        options = [];
        choice = -1;
    }

    private function loadCard(data as Dictionary) as Boolean {
        var prompt = data["question"];
        var identifier = data["card"];
        var labels = data["options"];
        if (!(prompt instanceof String) || !(identifier instanceof String)
            || !(labels instanceof Array) || labels.size() < 2 || labels.size() > 3) {
            return false;
        }
        var font = Graphics.FONT_XTINY;
        var wrapped = Graphics.fitTextToArea(prompt, font, 184, 76, false);
        if (wrapped == null) {
            return false;
        }
        var choices = [] as Array<String>;
        for (var i = 0; i < labels.size(); i += 1) {
            var label = labels[i];
            if (!(label instanceof String)
                || label.find("\n") != null || label.find("\r") != null
                || Graphics.fitTextToArea("> " + label, font, 176, Graphics.getFontHeight(font), false) == null) {
                return false;
            }
            choices.add(label);
        }
        question = wrapped;
        card = identifier;
        options = choices;
        return true;
    }

    function checkAgain() as Void {
        send(false);
    }

    function move(direction as Number) as Boolean {
        if (state.equals("question")) {
            if (choice < 0) {
                choice = direction > 0 ? 0 : options.size() - 1;
            } else {
                choice = (choice + direction + options.size()) % options.size();
            }
            WatchUi.requestUpdate();
            return true;
        }
        if (state.equals("working")) {
            remainingChecks = 6;
            send(false);
            return true;
        }
        return false;
    }

    function select() as Boolean {
        if (pending != null) {
            return true;
        }
        if (state.equals("question")) {
            if (choice >= 0) {
                state = "review";
                WatchUi.requestUpdate();
            }
        } else if (state.equals("review") || state.equals("unconfirmed")) {
            remainingChecks = 6;
            send(true);
        } else {
            remainingChecks = 6;
            send(false);
        }
        return true;
    }

    function back() as Boolean {
        if (state.equals("review")) {
            state = "question";
            WatchUi.requestUpdate();
            return true;
        }
        return false;
    }

    private function title() as String {
        switch (state) {
            case "loading": return "Checking Vega…";
            case "working": return "Vega is working";
            case "sending": return "Sending…";
            case "accepted": return "Answer sent";
            case "unconfirmed": return "Couldn’t confirm";
            case "needs_phone": return "Answer on iPhone";
            case "not_shared": return "Share a run on iPhone";
            case "no_phone": return "iPhone not responding";
            case "finished": return "Run finished";
            case "stale": return "Question changed";
            default: return "Vega unavailable";
        }
    }

    function onUpdate(dc as Graphics.Dc) as Void {
        dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_BLACK);
        dc.clear();
        var center = dc.getWidth() / 2;
        var font = Graphics.FONT_XTINY;
        var align = Graphics.TEXT_JUSTIFY_CENTER;
        dc.drawText(center, 27, font, "VEGA", align);
        if (state.equals("question")) {
            dc.drawText(center, 55, font, question, align);
            for (var i = 0; i < options.size(); i += 1) {
                dc.drawText(center, 133 + i * 22, font, (i == choice ? "> " : "") + options[i], align);
            }
            dc.drawText(center, 208, font, "UP/DOWN · START", align);
        } else if (state.equals("review")) {
            dc.drawText(center, 80, font, "Send answer?", align);
            dc.drawText(center, 119, font, options[choice], align);
            dc.drawText(center, 168, font, "START sends", align);
            dc.drawText(center, 193, font, "BACK goes back", align);
        } else {
            dc.drawText(center, 110, font, title(), align);
            if (state.equals("unconfirmed")) {
                dc.drawText(center, 160, font, "START retries", align);
            } else if (pending == null && !state.equals("accepted")) {
                dc.drawText(center, 160, font, "START checks again", align);
            }
        }
    }
}

class VegaButtons extends WatchUi.BehaviorDelegate {
    private var view as VegaView;

    function initialize(screen as VegaView) {
        BehaviorDelegate.initialize();
        view = screen;
    }

    function onNextPage() as Boolean { return view.move(1); }
    function onPreviousPage() as Boolean { return view.move(-1); }
    function onSelect() as Boolean { return view.select(); }
    function onBack() as Boolean { return view.back(); }
}

class VegaTransmitListener extends Communications.ConnectionListener {
    private var failed as Method(id as String) as Void;
    private var requestId as String;

    function initialize(callback as Method(id as String) as Void, id as String) {
        ConnectionListener.initialize();
        failed = callback;
        requestId = id;
    }

    function onError() as Void {
        failed.invoke(requestId);
    }
}
