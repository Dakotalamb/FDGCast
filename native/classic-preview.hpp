// FDGCast: host OBS's existing editor without duplicating rendering or controls.
#pragma once
#include <QDockWidget>
#include <QMainWindow>
#include <QPointer>
#include <QVBoxLayout>

class ClassicPreviewHost : public QWidget {
    QPointer<QMainWindow> main;
    QPointer<QWidget> editor;
public:
    explicit ClassicPreviewHost(QMainWindow *window) : QWidget(window), main(window)
    {
        // Keep a stable native parent for the OBS display while the dock floats.
        setAttribute(Qt::WA_NativeWindow);
        auto *layout = new QVBoxLayout(this);
        layout->setContentsMargins(0, 0, 0, 0);
        setAutoFillBackground(true);
        setMinimumSize(100, 60);
    }
    bool attach()
    {
        if (editor) return true;
        if (!main || !main->centralWidget() || !parentWidget()) return false;
        auto *candidate = main->centralWidget();
        if (!candidate->findChild<QWidget *>("preview") ||
            !candidate->findChild<QWidget *>("previewContainer")) return false;
        // takeCentralWidget() calls setParent(nullptr), making the editor a
        // temporary top-level window. Remove only its layout item instead;
        // transfer it directly between two already-parented widgets.
        main->layout()->removeWidget(candidate);
        if (main->centralWidget()) return false;
        editor = candidate;
        layout()->addWidget(editor);
        editor->show();
        return true;
    }
    void restore()
    {
        if (!editor || !main || main->centralWidget()) return;
        layout()->removeWidget(editor);
        main->setCentralWidget(editor);
        editor->show();
        editor.clear();
    }
    bool attached() const { return !editor.isNull(); }
    ~ClassicPreviewHost() override { restore(); }
};

// Register this custom dock before attaching the editor. OBS's convenience
// add_dock_by_id API floats a new dock after parenting its contents, which would
// add an extra window transition while OBS's native display is already inside.
class ClassicPreviewDock : public QDockWidget {
    ClassicPreviewHost *content;
public:
    ClassicPreviewDock(QMainWindow *window, const char *id)
        : QDockWidget("FDGCast Classic Preview", window), content(new ClassicPreviewHost(window))
    {
        setObjectName(QString::fromUtf8(id));
        setAttribute(Qt::WA_NativeWindow);
        setAllowedAreas(Qt::AllDockWidgetAreas);
        setWidget(content);
    }
    bool attach() { return content->attach(); }
    void restore() { content->restore(); }
    bool attached() const { return content->attached(); }
    ~ClassicPreviewDock() override { restore(); }
};
