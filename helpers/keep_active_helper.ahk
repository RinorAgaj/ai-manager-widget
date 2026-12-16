#Requires AutoHotkey v2.0
#SingleInstance Off
#NoTrayIcon
Persistent

; AI Manager - Keep Active helper (AutoHotkey v2).
;
; Timed and unlimited activity share the same reversible pointer movement.

global KEEP_AWAKE_INTERVAL_MS := 120000
global KEEP_AWAKE_MOVE_PX := 1
global MAX_DURATION_MINUTES := 5000000

global keepState := {
    phase: "Idle",
    mode: "Unlimited",
    deadlineTick: 0,
    remainingMs: 0,
    direction: 1
}
global statusPath := A_Args.Length >= 1 ? A_Args[1] : ""
global ownerPid := A_Args.Length >= 2 ? Integer(A_Args[2]) : 0
global statusDetail := ""
global jiggleCount := 0
global lastJiggleUtc := ""

CoordMode("Mouse", "Screen")
OnMessage(0x004A, OnCopyData)
OnExit(HelperExit)
SetTimer(RefreshKeep, 1000)
WriteStatus()

NowTick() {
    return DllCall("Kernel32\GetTickCount64", "UInt64")
}

; ----------------------------------------------------------- commands
OnCopyData(wParam, lParam, msg, hwnd) {
    size := NumGet(lParam, A_PtrSize, "UInt")
    dataPtr := NumGet(lParam, A_PtrSize * 2, "Ptr")
    command := StrGet(dataPtr, size // 2, "UTF-16")
    ; Never do work inside the sender's SendMessage call.
    SetTimer(() => HandleCommand(command), -1)
    return 1
}

HandleCommand(command) {
    global keepState, statusDetail
    parts := StrSplit(Trim(command), " ")
    verb := parts.Length >= 1 ? parts[1] : ""
    switch verb {
        case "start":
            timed := parts.Length >= 2 && parts[2] = "timed"
            minutes := parts.Length >= 3 ? parts[3] : ""
            StartKeepAwake(timed, minutes)
        case "pause":
            if keepState.phase = "Active"
                ToggleKeepAwakePause()
        case "resume":
            if keepState.phase = "Paused"
                ToggleKeepAwakePause()
        case "stop":
            StopKeepAwake()
        case "quit":
            ExitApp()
        default:
            statusDetail := "Unknown command"
    }
    WriteStatus()
}

; ------------------------------------- activity logic
StartKeepAwake(timed, minutesText) {
    global keepState, KEEP_AWAKE_INTERVAL_MS, statusDetail, MAX_DURATION_MINUTES

    if keepState.phase = "Active" || keepState.phase = "Paused"
        return

    if timed {
        if !RegExMatch(minutesText, "^\d+$") || Integer(minutesText) <= 0 || Integer(minutesText) > MAX_DURATION_MINUTES {
            keepState.phase := "Error"
            statusDetail := "Keep Awake duration must be a positive whole number of minutes."
            return
        }
        minutes := Integer(minutesText)

        keepState.mode := "Timed"
        keepState.remainingMs := minutes * 60000
        keepState.deadlineTick := NowTick() + keepState.remainingMs
    } else {
        keepState.mode := "Unlimited"
        keepState.remainingMs := 0
        keepState.deadlineTick := 0
    }

    keepState.phase := "Active"
    keepState.direction := 1
    statusDetail := keepState.mode
    SetTimer(KeepAwakeJiggle, KEEP_AWAKE_INTERVAL_MS)
}

ToggleKeepAwakePause() {
    global keepState, KEEP_AWAKE_INTERVAL_MS, statusDetail

    if keepState.phase = "Active" {
        if keepState.mode = "Timed" {
            keepState.remainingMs := Max(0, keepState.deadlineTick - NowTick())
            keepState.deadlineTick := 0
            if keepState.remainingMs <= 0 {
                CompleteKeepAwake()
                return
            }
        }

        keepState.phase := "Paused"
        SetTimer(KeepAwakeJiggle, 0)
        statusDetail := keepState.mode
        return
    }

    if keepState.phase = "Paused" {
        if keepState.mode = "Timed"
            keepState.deadlineTick := NowTick() + keepState.remainingMs

        keepState.phase := "Active"
        statusDetail := keepState.mode
        SetTimer(KeepAwakeJiggle, KEEP_AWAKE_INTERVAL_MS)
    }
}

StopKeepAwake() {
    global keepState, statusDetail

    if keepState.phase != "Active" && keepState.phase != "Paused"
        return

    SetTimer(KeepAwakeJiggle, 0)
    keepState.phase := "Cancelled"
    keepState.deadlineTick := 0
    keepState.remainingMs := 0
    statusDetail := "Stopped by user"
}

CompleteKeepAwake() {
    global keepState, statusDetail

    SetTimer(KeepAwakeJiggle, 0)
    keepState.phase := "Completed"
    keepState.deadlineTick := 0
    keepState.remainingMs := 0
    statusDetail := "Timed session finished"
}

KeepAwakeJiggle(*) {
    global keepState, KEEP_AWAKE_MOVE_PX, statusDetail, jiggleCount, lastJiggleUtc

    if keepState.phase != "Active"
        return

    try {
        MouseGetPos(&originalX, &originalY)
        movementDirection := keepState.direction
        virtualLeft := SysGet(76)
        virtualRight := virtualLeft + SysGet(78) - 1
        targetX := originalX + (KEEP_AWAKE_MOVE_PX * movementDirection)

        if targetX < virtualLeft || targetX > virtualRight {
            movementDirection := -movementDirection
            targetX := originalX + (KEEP_AWAKE_MOVE_PX * movementDirection)
        }

        MouseMove(targetX, originalY, 0)
        Sleep(50)
        MouseMove(originalX, originalY, 0)
        keepState.direction := -movementDirection
        jiggleCount += 1
        lastJiggleUtc := A_NowUTC
    } catch {
        SetTimer(KeepAwakeJiggle, 0)
        keepState.phase := "Error"
        keepState.deadlineTick := 0
        keepState.remainingMs := 0
        statusDetail := "Mouse movement failed"
    }
    WriteStatus()
}

; Update status and check that the parent process is still running.
RefreshKeep(*) {
    global keepState, ownerPid

    if ownerPid && !ProcessExist(ownerPid)
        ExitApp()

    currentTick := NowTick()

    if keepState.phase = "Active" && keepState.mode = "Timed" {
        keepState.remainingMs := Max(0, keepState.deadlineTick - currentTick)
        if keepState.remainingMs <= 0
            CompleteKeepAwake()
    }
    WriteStatus()
}

; ------------------------------------------------------------- status I/O
JsonText(value) {
    value := StrReplace(value, "\", "\\")
    value := StrReplace(value, Chr(34), "\" . Chr(34))
    return Chr(34) . value . Chr(34)
}

WriteStatus() {
    global keepState, statusPath, statusDetail, jiggleCount, lastJiggleUtc, KEEP_AWAKE_INTERVAL_MS
    if statusPath = ""
        return
    text := "{"
        . Chr(34) . "phase" . Chr(34) . ":" . JsonText(keepState.phase) . ","
        . Chr(34) . "mode" . Chr(34) . ":" . JsonText(keepState.mode) . ","
        . Chr(34) . "remainingMs" . Chr(34) . ":" . keepState.remainingMs . ","
        . Chr(34) . "detail" . Chr(34) . ":" . JsonText(statusDetail) . ","
        . Chr(34) . "jiggles" . Chr(34) . ":" . jiggleCount . ","
        . Chr(34) . "lastJiggleUtc" . Chr(34) . ":" . JsonText(lastJiggleUtc) . ","
        . Chr(34) . "intervalMs" . Chr(34) . ":" . KEEP_AWAKE_INTERVAL_MS . ","
        . Chr(34) . "hwnd" . Chr(34) . ":" . A_ScriptHwnd . ","
        . Chr(34) . "pid" . Chr(34) . ":" . ProcessExist() . ","
        . Chr(34) . "updatedUtc" . Chr(34) . ":" . JsonText(A_NowUTC)
        . "}"
    tmp := statusPath . ".tmp"
    try {
        f := FileOpen(tmp, "w", "UTF-8-RAW")
        f.Write(text)
        f.Close()
        FileMove(tmp, statusPath, 1)
    }
}

HelperExit(*) {
    global keepState
    SetTimer(KeepAwakeJiggle, 0)
    SetTimer(RefreshKeep, 0)
    keepState.phase := "Exited"
    WriteStatus()
}
