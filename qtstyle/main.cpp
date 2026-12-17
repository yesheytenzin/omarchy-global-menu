#include <QApplication>
#include <QEvent>
#include <QMenuBar>
#include <QProxyStyle>
#include <QStyle>
#include <QStyleFactory>
#include <QStylePlugin>
#include <QTimer>
#include <QVariant>
#include <QWidget>

// Wraps Omarchy's qtengine style and hides every QMenuBar while the global
// menu plugin is active. Qt keeps the accessible menu tree of a hidden
// QMenuBar, so the plugin can still show the real menus in the bar.
class OmarchyGlobalMenuStyle : public QProxyStyle {
public:
    OmarchyGlobalMenuStyle() : QProxyStyle() {
        QStyle *base = QStyleFactory::create(QStringLiteral("qtengine"));
        if (!base) base = QStyleFactory::create(QStringLiteral("Fusion"));
        if (base) setBaseStyle(base);
        if (qApp) startPolling(qApp);
    }

    void startPolling(QApplication *app) {
        if (!app || sweepTimer) return;
        app->installEventFilter(this);
        sweepTimer = new QTimer(app);
        sweepTimer->setInterval(750);
        QObject::connect(sweepTimer, &QTimer::timeout, this, [this]() { sweep(); });
        sweepTimer->start();
        for (int delay : {0, 60, 180, 450, 1100}) {
            QTimer::singleShot(delay, app, [this]() { sweep(); });
        }
    }

    void sweep() {
        if (!qApp) return;
        const auto widgets = QApplication::allWidgets();
        for (QWidget *widget : widgets) {
            if (auto *bar = qobject_cast<QMenuBar *>(widget)) {
                if (bar->isVisible()) hideBar(bar);
            }
        }
    }

    void hideBar(QMenuBar *bar) {
        if (!bar || bar->property("omarchyGlobalMenuHiding").toBool()) return;
        bar->setProperty("omarchyGlobalMenuHiding", true);
        bar->hide();
        bar->setProperty("omarchyGlobalMenuHiding", false);
    }

    bool eventFilter(QObject *obj, QEvent *event) override {
        if (event->type() == QEvent::Polish || event->type() == QEvent::PolishRequest
            || event->type() == QEvent::Show) {
            if (auto *bar = qobject_cast<QMenuBar *>(obj)) hideBar(bar);
        }
        return QProxyStyle::eventFilter(obj, event);
    }

    void polish(QWidget *widget) override {
        QProxyStyle::polish(widget);
        if (auto *bar = qobject_cast<QMenuBar *>(widget)) hideBar(bar);
    }

    void polish(QApplication *app) override {
        QProxyStyle::polish(app);
        startPolling(app);
    }

private:
    QTimer *sweepTimer = nullptr;
};

class OmarchyGlobalMenuStylePlugin : public QStylePlugin {
    Q_OBJECT
    Q_PLUGIN_METADATA(IID "org.qt-project.Qt.QStyleFactoryInterface" FILE "omarchyglobalmenu.json")
public:
    QStyle *create(const QString &key) override {
        const QString k = key.toLower();
        if (k == QStringLiteral("omarchyglobalmenu") || k == QStringLiteral("omarchy-global-menu"))
            return new OmarchyGlobalMenuStyle();
        return nullptr;
    }
};

#include "main.moc"
