#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#include <windows.h>
#include <stdio.h>
#include <wchar.h>

static void trim_trailing_ws(wchar_t *s) {
    size_t len = wcslen(s);
    while (len > 0 && (s[len - 1] == L'\r' || s[len - 1] == L'\n' || s[len - 1] == L' ' || s[len - 1] == L'\t')) {
        s[--len] = L'\0';
    }
}

static int resolve_base_pythonw(const wchar_t *app_dir, wchar_t *out_exe, size_t cap) {
    wchar_t cfg_path[MAX_PATH];
    _snwprintf(cfg_path, MAX_PATH, L"%s\\.venv\\pyvenv.cfg", app_dir);
    FILE *fp = _wfopen(cfg_path, L"rt, ccs=UTF-8");
    if (fp) {
        wchar_t line[512];
        while (fgetws(line, 512, fp)) {
            if (wcsncmp(line, L"home", 4) == 0) {
                wchar_t *eq = wcschr(line, L'=');
                if (eq) {
                    eq++;
                    while (*eq == L' ' || *eq == L'\t') eq++;
                    trim_trailing_ws(eq);
                    _snwprintf(out_exe, cap, L"%s\\pythonw.exe", eq);
                    if (GetFileAttributesW(out_exe) != INVALID_FILE_ATTRIBUTES) {
                        fclose(fp);
                        return 1;
                    }
                }
            }
        }
        fclose(fp);
    }
    _snwprintf(out_exe, cap, L"%s\\.venv\\Scripts\\pythonw.exe", app_dir);
    return GetFileAttributesW(out_exe) != INVALID_FILE_ATTRIBUTES;
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, LPWSTR lpCmdLine, int nShowCmd) {
    (void)hInst; (void)hPrev; (void)nShowCmd;

    int is_tray_only = (lpCmdLine && wcsstr(lpCmdLine, L"--tray") != NULL);
    if (!is_tray_only) {
        AllowSetForegroundWindow(ASFW_ANY);
    }

    // If app is already running, signal it to open the Control Center UI (unless --tray)
    HANDLE hEvt = OpenEventW(EVENT_MODIFY_STATE, FALSE, L"Local\\FootyNotificationOpenUIEvent");
    if (hEvt) {
        if (!is_tray_only) {
            SetEvent(hEvt);
        }
        CloseHandle(hEvt);
        return 0;
    }

    wchar_t exe_path[MAX_PATH];
    GetModuleFileNameW(NULL, exe_path, MAX_PATH);
    wchar_t *slash = wcsrchr(exe_path, L'\\');
    if (slash) *slash = L'\0';

    wchar_t py_exe[MAX_PATH];
    if (!resolve_base_pythonw(exe_path, py_exe, MAX_PATH)) {
        MessageBoxW(NULL, L"Could not locate Python runtime in .venv.", L"Footy Notifier", MB_OK | MB_ICONERROR);
        return 1;
    }

    // Set PYTHONPATH directly so base pythonw.exe runs without the 6MB uv launcher shim
    wchar_t py_path[1024];
    _snwprintf(py_path, 1024, L"%s;%s\\.venv\\Lib\\site-packages", exe_path, exe_path);
    SetEnvironmentVariableW(L"PYTHONPATH", py_path);

    wchar_t cmd_line[1024];
    if (lpCmdLine && wcslen(lpCmdLine) > 0) {
        _snwprintf(cmd_line, 1024, L"\"%s\" -m app.main %s", py_exe, lpCmdLine);
    } else {
        _snwprintf(cmd_line, 1024, L"\"%s\" -m app.main", py_exe);
    }

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    ZeroMemory(&pi, sizeof(pi));

    if (!CreateProcessW(NULL, cmd_line, NULL, NULL, FALSE, DETACHED_PROCESS | CREATE_NO_WINDOW, NULL, exe_path, &si, &pi)) {
        MessageBoxW(NULL, L"Failed to start Footy Notifier.", L"Footy Notifier", MB_OK | MB_ICONERROR);
        return 1;
    }

    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    return 0;
}
