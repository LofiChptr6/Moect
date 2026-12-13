"""Moect's local archive reader for macOS, using AppKit through PyObjC."""
import argparse
import json
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import AppKit as NS
import objc
from Foundation import (NSAttributedString, NSIndexSet, NSMakeRange, NSMakeRect,
                        NSMakeSize, NSMutableAttributedString, NSObject)
from PyObjCTools import AppHelper

from core.local_archive import ArchiveAPI, LocalArchive

LEFT = NS.NSViewMaxXMargin
TOP = NS.NSViewMinYMargin
RIGHT = NS.NSViewMinXMargin
GROW = NS.NSViewWidthSizable
TALL = NS.NSViewHeightSizable


def attributed(text, font, color):
    return NSAttributedString.alloc().initWithString_attributes_(
        text, {NS.NSFontAttributeName: font, NS.NSForegroundColorAttributeName: color})


def label(text, size=13, bold=False):
    field = NS.NSTextField.labelWithString_(text)
    field.setFont_((NS.NSFont.boldSystemFontOfSize_ if bold else NS.NSFont.systemFontOfSize_)(size))
    field.setLineBreakMode_(NS.NSLineBreakByTruncatingTail)
    return field


def load_archive(path):
    archive = LocalArchive(path)
    try:
        sessions = archive.source.sessions()['sessions']
        if not sessions:
            raise ValueError('No conversations in this archive.')
        return archive, sessions
    except BaseException:
        archive.close()
        raise


class Reader(NSObject):
    def applicationDidFinishLaunching_(self, notification):
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.archive = self.api = self.current = None
        self.sessions = self.filtered = []
        self.busy = self.quitting = False
        self.cursors = [None]
        self.more = None
        self.buildWindow()
        self.window.center()
        self.window.makeKeyAndOrderFront_(None)
        NS.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        if self.smoke:
            self.openDemo_(None)

    @objc.python_method
    def add(self, control, frame, resize=LEFT | TOP):
        control.setFrame_(NSMakeRect(*frame))
        control.setAutoresizingMask_(resize)
        self.window.contentView().addSubview_(control)
        return control

    @objc.python_method
    def button(self, name, action, frame, resize=LEFT | TOP):
        control = NS.NSButton.buttonWithTitle_target_action_(name, self, action)
        control.setBezelStyle_(NS.NSBezelStyleRounded)
        return self.add(control, frame, resize)

    @objc.python_method
    def buildWindow(self):
        style = (NS.NSWindowStyleMaskTitled | NS.NSWindowStyleMaskClosable |
                 NS.NSWindowStyleMaskMiniaturizable | NS.NSWindowStyleMaskResizable)
        self.window = NS.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 990, 650), style, NS.NSBackingStoreBuffered, False)
        self.window.setTitle_('Moect')
        self.window.setContentMinSize_(NSMakeSize(875, 475))
        self.window.setReleasedWhenClosed_(False)
        self.openButton = self.button('Open Archive…', 'openArchive:', (12, 603, 145, 32))
        self.demoButton = self.button('Try Demo', 'openDemo:', (161, 603, 98, 32))
        self.title = self.add(label('Local archive', 17, True), (284, 605, 410, 26), GROW | TOP)
        self.exportButton = self.button('Export JSONL…', 'saveChat:', (707, 603, 136, 32), RIGHT | TOP)
        self.apiButton = self.button('Enable MCP', 'toggleAPI:', (846, 603, 132, 32), RIGHT | TOP)
        self.names = self.add(NS.NSSearchField.alloc().init(), (17, 565, 238, 26))
        self.names.setPlaceholderString_('Filter conversations')
        self.names.setDelegate_(self)
        self.search = self.add(NS.NSSearchField.alloc().init(), (284, 565, 483, 26), GROW | TOP)
        self.search.setPlaceholderString_('Search messages or senders, then press Return')
        self.search.setTarget_(self)
        self.search.setAction_('findText:')
        self.search.setSendsWholeSearchString_(True)
        self.back = self.button('Older', 'older:', (778, 562, 96, 32), RIGHT | TOP)
        self.forward = self.button('Newer', 'newer:', (878, 562, 100, 32), RIGHT | TOP)

        sidebar = self.add(NS.NSScrollView.alloc().init(), (17, 43, 238, 507), LEFT | TALL)
        sidebar.setHasVerticalScroller_(True)
        self.table = NS.NSTableView.alloc().initWithFrame_(sidebar.bounds())
        column = NS.NSTableColumn.alloc().initWithIdentifier_('chat')
        column.setWidth_(230)
        column.setEditable_(False)
        column.dataCell().setFont_(NS.NSFont.systemFontOfSize_(13))
        column.dataCell().setLineBreakMode_(NS.NSLineBreakByTruncatingTail)
        self.table.addTableColumn_(column)
        self.table.setHeaderView_(None)
        self.table.setRowHeight_(30)
        self.table.setDataSource_(self)
        self.table.setDelegate_(self)
        self.table.setAllowsMultipleSelection_(False)
        self.table.setColumnAutoresizingStyle_(NS.NSTableViewLastColumnOnlyAutoresizingStyle)
        sidebar.setDocumentView_(self.table)
        self.table.sizeLastColumnToFit()

        scroll = self.add(NS.NSScrollView.alloc().init(), (284, 43, 689, 507), GROW | TALL)
        scroll.setHasVerticalScroller_(True)
        self.text = NS.NSTextView.alloc().initWithFrame_(scroll.bounds())
        self.text.setEditable_(False)
        self.text.setSelectable_(True)
        self.text.setTextContainerInset_(NSMakeSize(16, 14))
        self.text.setHorizontallyResizable_(False)
        self.text.setVerticallyResizable_(True)
        self.text.setAutoresizingMask_(GROW)
        self.text.textContainer().setWidthTracksTextView_(True)
        self.text.setFont_(NS.NSFont.systemFontOfSize_(15))
        self.text.setString_('Open a Moect HTML, JSON or JSONL export, or choose a readable SQLite backup folder.')
        scroll.setDocumentView_(self.text)
        self.status = self.add(label('Choose an archive to start.'), (17, 11, 706, 21), GROW)
        self.status.setTextColor_(NS.NSColor.secondaryLabelColor())
        self.apiStatus = self.add(label('MCP off'), (730, 11, 242, 21), RIGHT)
        self.apiStatus.setAlignment_(NS.NSTextAlignmentRight)
        self.controls()
        bar = NS.NSMenu.alloc().init()
        for name, entries in [
                ('Moect', [('Quit Moect', 'terminate:', 'q')]),
                ('File', [('Open Archive…', 'openArchive:', 'o'), ('Export JSONL…', 'saveChat:', 'e'),
                          ('Close', 'performClose:', 'w')]),
                ('Edit', [('Cut', 'cut:', 'x'), ('Copy', 'copy:', 'c'), ('Paste', 'paste:', 'v'),
                          ('Select All', 'selectAll:', 'a'), ('Find', 'focusSearch:', 'f')])]:
            menu = NS.NSMenu.alloc().initWithTitle_(name)
            item = NS.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(name, None, '')
            bar.addItem_(item)
            item.setSubmenu_(menu)
            for title, action, key in entries:
                entry = menu.addItemWithTitle_action_keyEquivalent_(title, action, key)
                if action in ('openArchive:', 'saveChat:', 'focusSearch:'):
                    entry.setTarget_(self)
        NS.NSApplication.sharedApplication().setMainMenu_(bar)

    @objc.python_method
    def controls(self):
        for control in (self.openButton, self.demoButton, self.table, self.names):
            control.setEnabled_(not self.busy)
        self.apiButton.setEnabled_(bool(self.archive) and not self.busy)
        self.back.setEnabled_(bool(self.more) and not self.busy)
        self.forward.setEnabled_(len(self.cursors) > 1 and not self.busy)
        for control in (self.exportButton, self.search):
            control.setEnabled_(bool(self.current) and not self.busy)

    @objc.python_method
    def submit(self, progress, work, complete):
        self.busy = True
        self.controls()
        self.status.setStringValue_(progress)

        def finish(future):
            if self.quitting:
                return
            self.busy = False
            try:
                result = future.result()
            except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
                message = str(exc) if type(exc) is ValueError else 'Check the archive format and file permissions.'
                self.status.setStringValue_(message)
            except Exception:
                self.status.setStringValue_('Could not read the selected archive or write the export.')
            else:
                complete(result)
            self.controls()

        self.worker.submit(work).add_done_callback(lambda result: AppHelper.callAfter(finish, result))

    def openArchive_(self, sender):
        if self.busy:
            return
        panel = NS.NSOpenPanel.openPanel()
        panel.setCanChooseDirectories_(True)
        panel.setCanChooseFiles_(True)
        panel.setAllowsMultipleSelection_(False)
        panel.setPrompt_('Open Archive')
        if panel.runModal() == NS.NSModalResponseOK:
            path = Path(panel.URL().path())
            self.submit('Opening archive…', lambda: load_archive(path), self.loaded)

    def openDemo_(self, sender):
        if not self.busy:
            self.submit('Opening demo…', lambda: load_archive(None), self.loaded)

    @objc.python_method
    def loaded(self, result):
        self.stopAPI()
        if self.archive:
            self.archive.close()
        self.archive, self.sessions = result
        self.window.setTitle_('Moect — ' + (self.archive.path.name if self.archive.path else 'Demo'))
        self.names.setStringValue_('')
        self.search.setStringValue_('')
        self.filtered = self.sessions
        self.current = None
        self.table.reloadData()
        self.table.selectRowIndexes_byExtendingSelection_(NSIndexSet.indexSetWithIndex_(0), False)
        if self.current is None:
            self.selectRow(0)

    def numberOfRowsInTableView_(self, table):
        return len(self.filtered)

    def tableView_objectValueForTableColumn_row_(self, table, column, row):
        return self.filtered[row]['display']

    def controlTextDidChange_(self, notification):
        if self.busy or notification.object() != self.names:
            return
        query = self.names.stringValue().casefold()
        self.filtered = [row for row in self.sessions
                         if query in (row['display'] + ' ' + row['username']).casefold()]
        self.table.reloadData()
        if self.current in self.filtered:
            row = self.filtered.index(self.current)
            self.table.selectRowIndexes_byExtendingSelection_(NSIndexSet.indexSetWithIndex_(row), False)
        else:
            self.table.deselectAll_(None)

    def tableViewSelectionDidChange_(self, notification):
        row = self.table.selectedRow()
        if not self.busy and 0 <= row < len(self.filtered):
            self.selectRow(row)

    @objc.python_method
    def selectRow(self, index):
        if self.current == self.filtered[index]:
            return
        self.current = self.filtered[index]
        self.title.setStringValue_(self.current['display'])
        self.search.setStringValue_('')
        self.text.setString_('')
        self.findText_(None)

    def focusSearch_(self, sender):
        self.window.makeFirstResponder_(self.search)

    def findText_(self, sender):
        if self.current and not self.busy:
            self.cursors = [None]
            self.query = self.search.stringValue()
            self.loadPage()

    def older_(self, sender):
        if self.more and not self.busy:
            self.cursors.append(self.more)
            self.loadPage()

    def newer_(self, sender):
        if len(self.cursors) > 1 and not self.busy:
            self.cursors.pop()
            self.loadPage()

    @objc.python_method
    def loadPage(self):
        self.more = None
        session = self.current['username']
        self.submit('Loading messages…', lambda: self.archive.source.messages(
            session, query=self.query, limit=100, before=self.cursors[-1]), self.render)

    @objc.python_method
    def render(self, page):
        self.more = page['cursor'] if page['more'] else None
        contents = NSMutableAttributedString.alloc().initWithString_('')
        for row in page['messages']:
            try:
                stamp = datetime.fromtimestamp(row['create_time']).strftime('%b %d, %Y   %H:%M')
            except (OSError, ValueError, OverflowError):
                stamp = ''
            sender = row.get('sender') or 'Unknown'
            color = NS.NSColor.controlAccentColor() if row.get('is_sender') else NS.NSColor.labelColor()
            contents.appendAttributedString_(attributed(sender, NS.NSFont.boldSystemFontOfSize_(13), color))
            contents.appendAttributedString_(attributed('     ' + stamp + '\n',
                NS.NSFont.systemFontOfSize_(11), NS.NSColor.secondaryLabelColor()))
            contents.appendAttributedString_(attributed((row.get('text') or '[Attachment]') + '\n\n',
                NS.NSFont.systemFontOfSize_(15), NS.NSColor.textColor()))
        self.text.textStorage().setAttributedString_(contents)
        if not page['messages']:
            self.text.setString_('No matching messages.')
        self.text.scrollRangeToVisible_(NSMakeRange(contents.length(), 0))
        self.status.setStringValue_(f"{len(self.sessions):,} conversations    ·    "
                                    f"{len(page['messages'])} messages on page {len(self.cursors)}")
        if self.smoke:
            AppHelper.callAfter(self.checkDemo)

    def saveChat_(self, sender):
        if self.busy or not self.current:
            return
        panel = NS.NSSavePanel.savePanel()
        panel.setTitle_('Export entire conversation as JSONL')
        panel.setNameFieldStringValue_('Conversation.jsonl')
        if panel.runModal() == NS.NSModalResponseOK:
            target = Path(panel.URL().path())
            row = self.current
            self.submit('Exporting conversation…',
                        lambda: self.archive.export(row['username'], row['display'], target),
                        lambda _: self.status.setStringValue_('Saved ' + target.name))

    def toggleAPI_(self, sender):
        if self.api:
            self.stopAPI()
        elif self.archive:
            try:
                self.api = ArchiveAPI(self.archive)
            except OSError:
                self.status.setStringValue_('Check access to ~/.config/moect and try again.')
                return
            self.apiButton.setTitle_('Disable MCP')
            self.apiStatus.setStringValue_('MCP available on this Mac')

    @objc.python_method
    def stopAPI(self):
        if self.api:
            self.api.close()
            self.api = None
        self.apiButton.setTitle_('Enable MCP')
        self.apiStatus.setStringValue_('MCP off')

    @objc.python_method
    def checkDemo(self):
        try:
            with tempfile.TemporaryDirectory() as state:
                with_api = ArchiveAPI(self.archive, state)
                try:
                    assert with_api.status()['mode'] == 'local-archive'
                    assert self.table.numberOfRows() == 7 and self.table.selectedRow() == 0
                    assert self.current['display'] == self.title.stringValue()
                    assert self.exportButton.isEnabled() and len(self.text.string()) > 0
                    saved = Path(state) / 'demo.jsonl'
                    self.archive.export(self.current['username'], self.current['display'], saved)
                    imported, sessions = load_archive(saved)
                    try:
                        assert sessions[0]['username'] == self.current['username']
                    finally:
                        imported.close()
                finally:
                    with_api.close()
            self.smoke.write_text(json.dumps({'appkit': True, 'demo': True}), encoding='utf-8')
        finally:
            NS.NSApplication.sharedApplication().terminate_(None)

    def applicationShouldTerminateAfterLastWindowClosed_(self, app):
        return True

    def applicationWillTerminate_(self, notification):
        self.quitting = True
        self.stopAPI()
        self.worker.shutdown(wait=True, cancel_futures=True)
        if self.archive:
            self.archive.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--smoke', type=Path, help='Check AppKit controls with fictional data, then quit')
    args = parser.parse_args()
    app = NS.NSApplication.sharedApplication()
    app.setActivationPolicy_(NS.NSApplicationActivationPolicyRegular)
    delegate = Reader.alloc().init()
    delegate.smoke = args.smoke
    app.setDelegate_(delegate)
    AppHelper.runEventLoop(argv=[])


if __name__ == '__main__':
    main()
